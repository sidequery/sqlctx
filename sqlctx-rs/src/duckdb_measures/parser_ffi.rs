//! Rust FFI bindings for DuckDB parser integration via C++
//!
//! This module provides Rust bindings that call the C++ parser functions
//! defined in yardstick_parser_ffi.cpp, which use DuckDB's native parser.
//!
//! Flow: Rust code -> calls extern "C" functions -> C++ uses duckdb::Parser -> returns C structs
//!
//! Memory model:
//! - C++ allocates memory using strdup/new
//! - Rust calls corresponding free functions to deallocate
//! - Safe wrappers handle cleanup via Drop trait or explicit cleanup

#![allow(clippy::not_unsafe_ptr_arg_deref)]

use std::cell::RefCell;
use std::ffi::{c_char, CStr, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;
use std::sync::OnceLock;

// =============================================================================
// C-compatible types matching yardstick_ffi.h
// =============================================================================

/// AT modifier type enum matching C definition
#[repr(u32)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum YardstickAtType {
    None = 0,
    AllGlobal = 1,
    AllDim = 2,
    Set = 3,
    Where = 4,
    Visible = 5,
    SetIn = 6,
}

impl TryFrom<u32> for YardstickAtType {
    type Error = u32;

    fn try_from(value: u32) -> Result<Self, Self::Error> {
        match value {
            0 => Ok(Self::None),
            1 => Ok(Self::AllGlobal),
            2 => Ok(Self::AllDim),
            3 => Ok(Self::Set),
            4 => Ok(Self::Where),
            5 => Ok(Self::Visible),
            6 => Ok(Self::SetIn),
            other => Err(other),
        }
    }
}

/// Single AT modifier matching C definition.
/// Stores raw `u32` across the C ABI to avoid UB on unvalidated enum discriminants.
#[repr(C)]
#[derive(Debug)]
pub struct YardstickAtModifier {
    pub at_type: u32,
    pub dimension: *const c_char,
    pub value: *const c_char,
}

impl Default for YardstickAtModifier {
    fn default() -> Self {
        Self {
            at_type: YardstickAtType::None as u32,
            dimension: ptr::null(),
            value: ptr::null(),
        }
    }
}

/// Information about a single AGGREGATE() call
#[repr(C)]
#[derive(Debug)]
pub struct YardstickAggregateCall {
    pub measure_name: *const c_char,
    pub start_pos: u32,
    pub end_pos: u32,
    pub modifiers: *mut YardstickAtModifier,
    pub modifier_count: usize,
    pub call_sql: *const c_char,
    pub is_window: bool,
    pub has_decorations: bool,
    pub export_state: bool,
    pub argument_start: u32,
}

/// List of AGGREGATE() calls found in SQL
#[repr(C)]
#[derive(Debug)]
pub struct YardstickAggregateCallList {
    pub calls: *mut YardstickAggregateCall,
    pub count: usize,
    pub error: *const c_char,
    pub native_parsed: bool,
}

#[repr(C)]
pub struct YardstickWindowSource {
    key: *const c_char,
    relation_name: *const c_char,
    alias: *const c_char,
    clean_select_sql: *const c_char,
    grouped: bool,
    dimension_names: *const *const c_char,
    dimension_expressions: *const *const c_char,
    dimension_count: usize,
}

#[repr(C)]
pub struct YardstickWindowCall {
    marker_name: *const c_char,
    source_key: *const c_char,
    expression_sql: *const c_char,
    modifiers: *const YardstickAtModifier,
    modifier_count: usize,
}

pub struct WindowSource {
    pub key: String,
    pub relation_name: String,
    pub alias: String,
    pub clean_select_sql: String,
    pub grouped: bool,
    pub dimensions: std::collections::HashMap<String, String>,
}

pub struct WindowCall {
    pub marker_name: String,
    pub source_key: String,
    pub expression_sql: String,
    pub modifiers: Vec<AtModifier>,
}

/// Information about a single SELECT item
#[repr(C)]
#[derive(Debug)]
pub struct YardstickSelectItem {
    pub expression_sql: *const c_char,
    pub alias: *const c_char,
    pub start_pos: u32,
    pub end_pos: u32,
    pub is_aggregate: bool,
    pub is_star: bool,
    pub is_measure_ref: bool,
    pub parameter_scalar: bool,
    pub contains_subquery: bool,
    pub contains_window: bool,
    pub reference_column: *const c_char,
    pub reference_qualifier: *const c_char,
    pub subquery_dimensions: *const *const c_char,
    pub subquery_dimension_count: usize,
}

/// Information about a table in FROM clause
#[repr(C)]
#[derive(Debug)]
pub struct YardstickTableRef {
    pub table_name: *const c_char,
    pub alias: *const c_char,
    pub is_subquery: bool,
    pub schema_qualified: bool,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct YardstickCteDefinition {
    pub start_pos: u32,
    pub end_pos: u32,
    pub recursive: bool,
}

#[repr(C)]
pub struct YardstickQueryScope {
    pub start_pos: u32,
    pub end_pos: u32,
    pub visible_ctes: *const *const c_char,
    pub visible_cte_count: usize,
    pub cte_definitions: *const YardstickCteDefinition,
    pub relation_input: bool,
}

#[repr(C)]
pub struct YardstickQueryScopeList {
    pub scopes: *const YardstickQueryScope,
    pub count: usize,
}

pub struct QueryScope {
    pub start: usize,
    pub end: usize,
    pub visible_ctes: Vec<String>,
    pub cte_definitions: Vec<YardstickCteDefinition>,
    pub relation_input: bool,
}

thread_local! {
    static QUERY_CTES: RefCell<Vec<String>> = const { RefCell::new(Vec::new()) };
    static QUERY_BINDING_CTES: RefCell<Vec<String>> = const { RefCell::new(Vec::new()) };
    static QUERY_PARENTS: RefCell<Vec<String>> = const { RefCell::new(Vec::new()) };
}

/// Binding-only definitions retain their declaration order and lexical scope.
pub struct BindingCteScopeGuard(Vec<String>);

impl BindingCteScopeGuard {
    pub fn enter(ctes: &[String]) -> Self {
        Self(QUERY_BINDING_CTES.with(|current| {
            let previous = current.borrow().clone();
            current.borrow_mut().extend_from_slice(ctes);
            previous
        }))
    }
}

impl Drop for BindingCteScopeGuard {
    fn drop(&mut self) {
        QUERY_BINDING_CTES.with(|current| current.replace(std::mem::take(&mut self.0)));
    }
}

/// Carry enclosing CTE visibility when a native query body is lowered alone.
/// Restoring on Drop also isolates recursive parser callbacks and unwinding.
pub struct QueryScopeGuard(Vec<String>, Vec<String>);

impl QueryScopeGuard {
    pub fn enter(ctes: &[String]) -> Self {
        Self::with_parents(ctes, Vec::new())
    }

    pub fn with_parents(ctes: &[String], parents: Vec<String>) -> Self {
        Self(
            QUERY_CTES.with(|current| {
                let previous = current.borrow().clone();
                current.borrow_mut().extend_from_slice(ctes);
                previous
            }),
            QUERY_PARENTS.with(|current| current.replace(parents)),
        )
    }
}

impl Drop for QueryScopeGuard {
    fn drop(&mut self) {
        QUERY_CTES.with(|current| current.replace(std::mem::take(&mut self.0)));
        QUERY_PARENTS.with(|current| current.replace(std::mem::take(&mut self.1)));
    }
}

/// Returns true if any enclosing correlated parent query contains `needle` (ASCII case-insensitive).
pub fn any_parent_query_contains_ascii_icase(needle: &str) -> bool {
    let lower_needle = needle.to_ascii_lowercase();
    QUERY_PARENTS.with(|parents| {
        parents
            .borrow()
            .iter()
            .any(|parent| parent.to_ascii_lowercase().contains(&lower_needle))
    })
}

/// Native shorthand operand and its exact source span.
#[repr(C)]
#[derive(Debug)]
pub struct YardstickMeasureReference {
    pub column: *const c_char,
    pub qualifier: *const c_char,
    pub start_pos: u32,
    pub end_pos: u32,
    pub replacement: *const c_char,
    pub in_where: bool,
    pub star: bool,
    pub expand_alias: bool,
    pub outer_capture: bool,
    pub lambda_start: u32,
    pub lambda_end: u32,
    pub volatile_start: u32,
    pub volatile_end: u32,
}

#[repr(C)]
#[derive(Debug)]
pub struct YardstickJoinEquality {
    pub source: *const c_char,
    pub outer_key: *const c_char,
    pub inner_key: *const c_char,
}

/// Full SELECT clause information
#[repr(C)]
#[derive(Debug)]
pub struct YardstickSelectInfo {
    pub items: *mut YardstickSelectItem,
    pub item_count: usize,
    pub tables: *mut YardstickTableRef,
    pub table_count: usize,
    pub primary_table: *const c_char,
    pub group_by_cols: *mut *const c_char,
    pub group_by_count: usize,
    pub has_group_by: bool,
    pub group_by_all: bool,
    pub has_aggregate: bool,
    pub where_clause: *const c_char,
    pub error: *const c_char,
    pub native_parsed: bool,
    pub at_references: *mut YardstickMeasureReference,
    pub at_reference_count: usize,
    pub measure_binding_error: *const c_char,
    pub has_join: bool,
    pub has_sample: bool,
    pub join_names: *mut *const c_char,
    pub join_expressions: *mut *const c_char,
    pub join_name_count: usize,
    pub join_equalities: *mut YardstickJoinEquality,
    pub join_equality_count: usize,
    pub join_alias_sql: *const c_char,
    pub expands_rows: bool,
    pub needs_projection: bool,
    pub volatile_projection: bool,
    pub replay_query_sql: *const c_char,
    pub replay_reserved_names: *mut *const c_char,
    pub replay_reserved_count: usize,
    pub expanded_group_sql: *const c_char,
}

/// Parsed expression information
#[repr(C)]
#[derive(Debug)]
pub struct YardstickExpressionInfo {
    pub sql: *const c_char,
    pub aggregate_func: *const c_char,
    pub inner_expr: *const c_char,
    pub is_aggregate: bool,
    pub is_identifier: bool,
    pub error: *const c_char,
    pub is_scalar: bool,
    pub argument_count: usize,
}

/// Measure definition from CREATE VIEW AS MEASURE
#[repr(C)]
#[derive(Debug)]
pub struct YardstickMeasureDef {
    pub column_name: *const c_char,
    pub expression: *const c_char,
    pub aggregate_func: *const c_char,
    pub is_derived: bool,
    pub expr_start: u32,
    pub name_end: u32,
    pub alias_sql: *const c_char,
}

/// Result from parsing CREATE VIEW with AS MEASURE
#[repr(C)]
#[derive(Debug)]
pub struct YardstickCreateViewInfo {
    pub is_measure_view: bool,
    pub view_name: *const c_char,
    pub clean_sql: *const c_char,
    pub measures: *mut YardstickMeasureDef,
    pub measure_count: usize,
    pub error: *const c_char,
    pub native_parsed: bool,
    pub metadata_query_sql: *const c_char,
    pub inherited_query_sql: *const c_char,
    pub inherited_fact_id: *const c_char,
    pub requires_binding: bool,
}

/// Single replacement in SQL text
#[repr(C)]
#[derive(Debug)]
pub struct YardstickReplacement {
    pub start_pos: u32,
    pub end_pos: u32,
    pub replacement: *const c_char,
}

#[repr(C)]
pub struct YardstickCurrentReference {
    pub dimension: *const c_char,
    pub start_pos: u32,
    pub end_pos: u32,
}

#[repr(C)]
pub struct YardstickCurrentReferenceList {
    pub references: *mut YardstickCurrentReference,
    pub count: usize,
    pub error: *const c_char,
}

// =============================================================================
// Typed C++ callback vtable (initialized once atomically via OnceLock)
// =============================================================================

type FnFindQueryScopes = unsafe extern "C" fn(*const c_char) -> *mut YardstickQueryScopeList;
type FnFreeQueryScopes = unsafe extern "C" fn(*mut YardstickQueryScopeList);
type FnFindCurrentReferences =
    unsafe extern "C" fn(*const c_char) -> *mut YardstickCurrentReferenceList;
type FnFreeCurrentReferences = unsafe extern "C" fn(*mut YardstickCurrentReferenceList);
type FnCurrentChoices = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    *const c_char,
    *const c_char,
    *mut *mut c_char,
) -> *mut c_char;
type FnCurrentDomain = unsafe extern "C" fn(*const c_char, *const c_char, bool) -> *mut c_char;
type FnExpressionsEqual = unsafe extern "C" fn(*const c_char, *const c_char) -> i32;
type FnRewriteVisibleFilter = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    *const *const c_char,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *mut *mut c_char,
    *mut *mut c_char,
) -> *mut c_char;
type FnFindAggregates = unsafe extern "C" fn(*const c_char) -> *mut YardstickAggregateCallList;
type FnFreeAggregateList = unsafe extern "C" fn(*mut YardstickAggregateCallList);
type FnParseSelect = unsafe extern "C" fn(
    *const c_char,
    *const *const c_char,
    usize,
    bool,
) -> *mut YardstickSelectInfo;
type FnFreeSelectInfo = unsafe extern "C" fn(*mut YardstickSelectInfo);
type FnParseExpression = unsafe extern "C" fn(*const c_char) -> *mut YardstickExpressionInfo;
type FnFreeExpressionInfo = unsafe extern "C" fn(*mut YardstickExpressionInfo);
type FnParseCreateView = unsafe extern "C" fn(*const c_char) -> *mut YardstickCreateViewInfo;
type FnFreeCreateViewInfo = unsafe extern "C" fn(*mut YardstickCreateViewInfo);
type FnReplaceRange = unsafe extern "C" fn(*const c_char, u32, u32, *const c_char) -> *mut c_char;
type FnApplyReplacements =
    unsafe extern "C" fn(*const c_char, *const YardstickReplacement, usize) -> *mut c_char;
type FnQualifyExpression =
    unsafe extern "C" fn(*const c_char, *const c_char, *const c_char) -> *mut c_char;
type FnInlineOrderBySubqueryAliases =
    unsafe extern "C" fn(*const c_char, *const *const c_char, usize) -> *mut c_char;
type FnFreeString = unsafe extern "C" fn(*mut c_char);
type FnDecorateMeasure = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    bool,
    *const *const c_char,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *mut *mut c_char,
) -> *mut c_char;
type FnWindowMarker =
    unsafe extern "C" fn(*const c_char, *const c_char, bool, *mut *mut c_char) -> *mut c_char;
type FnRewriteMeasureWindows = unsafe extern "C" fn(
    *const c_char,
    *const YardstickWindowSource,
    usize,
    *const YardstickWindowCall,
    usize,
    *const *const c_char,
    usize,
    *const *const c_char,
    usize,
    *mut *mut c_char,
) -> *mut c_char;
type FnResolveMeasureReference = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    *const *const c_char,
    usize,
    *mut *mut c_char,
) -> *mut c_char;
type FnExpandAggregateCall = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    *const YardstickAtModifier,
    usize,
    *const c_char,
    *const c_char,
    *const c_char,
    *const *const c_char,
    usize,
) -> *mut c_char;

struct ParserFfiVtable {
    find_aggregates: FnFindAggregates,
    free_aggregate_list: FnFreeAggregateList,
    parse_select: FnParseSelect,
    free_select_info: FnFreeSelectInfo,
    parse_expression: FnParseExpression,
    free_expression_info: FnFreeExpressionInfo,
    parse_create_view: FnParseCreateView,
    free_create_view_info: FnFreeCreateViewInfo,
    replace_range: FnReplaceRange,
    apply_replacements: FnApplyReplacements,
    qualify_expression: FnQualifyExpression,
    inline_order_by_subquery_aliases: FnInlineOrderBySubqueryAliases,
    free_string: FnFreeString,
    expand_aggregate_call: FnExpandAggregateCall,
    find_current_references: FnFindCurrentReferences,
    free_current_references: FnFreeCurrentReferences,
    current_choices: FnCurrentChoices,
    current_domain: FnCurrentDomain,
    expressions_equal: FnExpressionsEqual,
    find_query_scopes: FnFindQueryScopes,
    free_query_scopes: FnFreeQueryScopes,
    rewrite_visible_filter: FnRewriteVisibleFilter,
    decorate_measure: FnDecorateMeasure,
    window_marker: FnWindowMarker,
    rewrite_measure_windows: FnRewriteMeasureWindows,
    resolve_measure_reference: FnResolveMeasureReference,
}

static PARSER_FFI: OnceLock<ParserFfiVtable> = OnceLock::new();

#[inline]
fn parser_ffi() -> Option<&'static ParserFfiVtable> {
    PARSER_FFI.get()
}

/// Returns true once the DuckDB C++ parser FFI callback vtable has been registered.
#[inline]
pub fn is_initialized() -> bool {
    parser_ffi().is_some()
}

#[inline]
fn slice_ptr_or_null<T>(slice: &[T]) -> *const T {
    if slice.is_empty() {
        ptr::null()
    } else {
        slice.as_ptr()
    }
}

#[inline]
fn check_u32_len(sql: &str) -> Result<(), String> {
    if sql.len() > u32::MAX as usize {
        Err("SQL input exceeds 4 GiB FFI span limit".to_string())
    } else {
        Ok(())
    }
}

/// Initialize function pointers - called by C++ at extension load time.
/// All 26 callbacks are published atomically via `OnceLock<ParserFfiVtable>`.
/// Any null callback is rejected without partial initialization.
#[no_mangle]
pub extern "C" fn yardstick_init_parser_ffi(
    find_aggregates: Option<FnFindAggregates>,
    free_aggregate_list: Option<FnFreeAggregateList>,
    parse_select: Option<FnParseSelect>,
    free_select_info: Option<FnFreeSelectInfo>,
    parse_expression: Option<FnParseExpression>,
    free_expression_info: Option<FnFreeExpressionInfo>,
    parse_create_view: Option<FnParseCreateView>,
    free_create_view_info: Option<FnFreeCreateViewInfo>,
    replace_range: Option<FnReplaceRange>,
    apply_replacements: Option<FnApplyReplacements>,
    qualify_expression: Option<FnQualifyExpression>,
    inline_order_by_subquery_aliases: Option<FnInlineOrderBySubqueryAliases>,
    free_string: Option<FnFreeString>,
    expand_aggregate_call: Option<FnExpandAggregateCall>,
    find_current_references: Option<FnFindCurrentReferences>,
    free_current_references: Option<FnFreeCurrentReferences>,
    current_choices: Option<FnCurrentChoices>,
    current_domain: Option<FnCurrentDomain>,
    expressions_equal: Option<FnExpressionsEqual>,
    find_query_scopes: Option<FnFindQueryScopes>,
    free_query_scopes: Option<FnFreeQueryScopes>,
    rewrite_visible_filter: Option<FnRewriteVisibleFilter>,
    decorate_measure: Option<FnDecorateMeasure>,
    window_marker: Option<FnWindowMarker>,
    rewrite_measure_windows: Option<FnRewriteMeasureWindows>,
    resolve_measure_reference: Option<FnResolveMeasureReference>,
) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        let (
            Some(find_aggregates),
            Some(free_aggregate_list),
            Some(parse_select),
            Some(free_select_info),
            Some(parse_expression),
            Some(free_expression_info),
            Some(parse_create_view),
            Some(free_create_view_info),
            Some(replace_range),
            Some(apply_replacements),
            Some(qualify_expression),
            Some(inline_order_by_subquery_aliases),
            Some(free_string),
            Some(expand_aggregate_call),
            Some(find_current_references),
            Some(free_current_references),
            Some(current_choices),
            Some(current_domain),
            Some(expressions_equal),
            Some(find_query_scopes),
            Some(free_query_scopes),
            Some(rewrite_visible_filter),
            Some(decorate_measure),
            Some(window_marker),
            Some(rewrite_measure_windows),
            Some(resolve_measure_reference),
        ) = (
            find_aggregates,
            free_aggregate_list,
            parse_select,
            free_select_info,
            parse_expression,
            free_expression_info,
            parse_create_view,
            free_create_view_info,
            replace_range,
            apply_replacements,
            qualify_expression,
            inline_order_by_subquery_aliases,
            free_string,
            expand_aggregate_call,
            find_current_references,
            free_current_references,
            current_choices,
            current_domain,
            expressions_equal,
            find_query_scopes,
            free_query_scopes,
            rewrite_visible_filter,
            decorate_measure,
            window_marker,
            rewrite_measure_windows,
            resolve_measure_reference,
        )
        else {
            return;
        };
        let _ = PARSER_FFI.set(ParserFfiVtable {
            find_aggregates,
            free_aggregate_list,
            parse_select,
            free_select_info,
            parse_expression,
            free_expression_info,
            parse_create_view,
            free_create_view_info,
            replace_range,
            apply_replacements,
            qualify_expression,
            inline_order_by_subquery_aliases,
            free_string,
            expand_aggregate_call,
            find_current_references,
            free_current_references,
            current_choices,
            current_domain,
            expressions_equal,
            find_query_scopes,
            free_query_scopes,
            rewrite_visible_filter,
            decorate_measure,
            window_marker,
            rewrite_measure_windows,
            resolve_measure_reference,
        });
    }));
}

/// None preserves the compatibility frontend when the native grammar is unavailable.
pub fn find_query_scopes(sql: &str) -> Option<Vec<QueryScope>> {
    let ffi = parser_ffi()?;
    check_u32_len(sql).ok()?;
    let sql = CString::new(sql).ok()?;
    unsafe {
        let list = (ffi.find_query_scopes)(sql.as_ptr());
        if list.is_null() {
            return None;
        }
        let count = (*list).count;
        if count > 0 && (*list).scopes.is_null() {
            (ffi.free_query_scopes)(list);
            return None;
        }
        let mut scopes = Vec::with_capacity(count);
        for index in 0..count {
            let scope = &*(*list).scopes.add(index);
            if scope.visible_cte_count > 0
                && (scope.visible_ctes.is_null() || scope.cte_definitions.is_null())
            {
                (ffi.free_query_scopes)(list);
                return None;
            }
            let mut visible_ctes = Vec::with_capacity(scope.visible_cte_count);
            for cte in 0..scope.visible_cte_count {
                let cte_ptr = *scope.visible_ctes.add(cte);
                let Some(name) = c_str_to_string(cte_ptr) else {
                    (ffi.free_query_scopes)(list);
                    return None;
                };
                visible_ctes.push(name);
            }
            scopes.push(QueryScope {
                relation_input: scope.relation_input,
                start: scope.start_pos as usize,
                end: scope.end_pos as usize,
                visible_ctes,
                cte_definitions: (0..scope.visible_cte_count)
                    .map(|cte| *scope.cte_definitions.add(cte))
                    .collect(),
            });
        }
        (ffi.free_query_scopes)(list);
        Some(scopes)
    }
}

/// Rebind the measure relation while retaining nested and ancestor references.
/// None keeps the compatibility frontend when native parsing is unavailable.
pub fn rewrite_visible_filter(
    expression: &str,
    local_alias: Option<&str>,
    dimension_expressions: &std::collections::HashMap<String, String>,
    excluded_dimensions: &[String],
    outer_expression: Option<&mut String>,
) -> Option<Result<String, String>> {
    let ffi = parser_ffi()?;
    let expression = match CString::new(expression) {
        Ok(value) => value,
        Err(error) => return Some(Err(format!("Invalid visible filter string: {error}"))),
    };
    let local_alias = match CString::new(local_alias.unwrap_or("")) {
        Ok(value) => value,
        Err(error) => return Some(Err(format!("Invalid local alias string: {error}"))),
    };
    let entries = match dimension_expressions
        .iter()
        .map(|(name, expression)| {
            Ok((
                CString::new(name.as_str()).map_err(|e| format!("Invalid dimension name: {e}"))?,
                CString::new(expression.as_str())
                    .map_err(|e| format!("Invalid dimension expression: {e}"))?,
            ))
        })
        .collect::<Result<Vec<_>, String>>()
    {
        Ok(entries) => entries,
        Err(error) => return Some(Err(error)),
    };
    let names: Vec<_> = entries.iter().map(|(name, _)| name.as_ptr()).collect();
    let expressions: Vec<_> = entries
        .iter()
        .map(|(_, expression)| expression.as_ptr())
        .collect();
    let excluded = match excluded_dimensions
        .iter()
        .map(|dimension| {
            CString::new(dimension.as_str()).map_err(|e| format!("Invalid excluded dimension: {e}"))
        })
        .collect::<Result<Vec<_>, String>>()
    {
        Ok(excluded) => excluded,
        Err(error) => return Some(Err(error)),
    };
    let excluded_pointers: Vec<_> = excluded
        .iter()
        .map(|dimension| dimension.as_ptr())
        .collect();
    let bindings = match QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|sql| {
                CString::new(sql.as_str()).map_err(|e| format!("Invalid binding CTE SQL: {e}"))
            })
            .collect::<Result<Vec<_>, String>>()
    }) {
        Ok(bindings) => bindings,
        Err(error) => return Some(Err(error)),
    };
    let binding_ptrs: Vec<_> = bindings.iter().map(|sql| sql.as_ptr()).collect();
    let parents = match QUERY_PARENTS.with(|queries| {
        queries
            .borrow()
            .iter()
            .map(|sql| {
                CString::new(sql.as_str()).map_err(|e| format!("Invalid parent query SQL: {e}"))
            })
            .collect::<Result<Vec<_>, String>>()
    }) {
        Ok(parents) => parents,
        Err(error) => return Some(Err(error)),
    };
    let parent_ptrs: Vec<_> = parents.iter().map(|sql| sql.as_ptr()).collect();
    unsafe {
        let mut error = ptr::null_mut();
        let mut outer = ptr::null_mut();
        let result = (ffi.rewrite_visible_filter)(
            expression.as_ptr(),
            local_alias.as_ptr(),
            slice_ptr_or_null(&names),
            slice_ptr_or_null(&expressions),
            names.len(),
            slice_ptr_or_null(&excluded_pointers),
            excluded_pointers.len(),
            slice_ptr_or_null(&binding_ptrs),
            binding_ptrs.len(),
            slice_ptr_or_null(&parent_ptrs),
            parent_ptrs.len(),
            if outer_expression.is_some() {
                &mut outer
            } else {
                ptr::null_mut()
            },
            &mut error,
        );
        let mut outer_err: Option<String> = None;
        if !outer.is_null() {
            match c_str_to_string_strict(outer) {
                Ok(Some(text)) => {
                    if let Some(sql) = outer_expression {
                        *sql = text;
                    }
                }
                Ok(None) => {}
                Err(err) => outer_err = Some(err),
            }
            (ffi.free_string)(outer);
        }
        if !error.is_null() {
            let text = CStr::from_ptr(error).to_string_lossy().into_owned();
            (ffi.free_string)(error);
            if !result.is_null() {
                (ffi.free_string)(result);
            }
            return Some(Err(text));
        }
        if let Some(err) = outer_err {
            if !result.is_null() {
                (ffi.free_string)(result);
            }
            return Some(Err(err));
        }
        if result.is_null() {
            return None;
        }
        let parsed = c_str_to_string_strict(result);
        (ffi.free_string)(result);
        match parsed {
            Ok(Some(text)) => Some(Ok(text)),
            Ok(None) => None,
            Err(err) => Some(Err(err)),
        }
    }
}

pub fn expressions_equal(left: &str, right: &str) -> Option<bool> {
    let ffi = parser_ffi()?;
    let (Ok(left), Ok(right)) = (CString::new(left), CString::new(right)) else {
        return Some(false);
    };
    let result = unsafe { (ffi.expressions_equal)(left.as_ptr(), right.as_ptr()) };
    (result >= 0).then_some(result == 1)
}

pub fn current_domain(values: &str, type_reference: &str, null_safe: bool) -> Option<String> {
    let ffi = parser_ffi()?;
    let values = CString::new(values).ok()?;
    let type_reference = CString::new(type_reference).ok()?;
    unsafe {
        let result = (ffi.current_domain)(values.as_ptr(), type_reference.as_ptr(), null_safe);
        let domain = c_str_to_string(result);
        if !result.is_null() {
            (ffi.free_string)(result);
        }
        domain
    }
}

pub fn current_choices(
    predicate: &str,
    dimension: &str,
    qualifier: Option<&str>,
    type_reference: &str,
    filters: &mut Vec<String>,
) -> Option<String> {
    let ffi = parser_ffi()?;
    let predicate = CString::new(predicate).ok()?;
    let dimension = CString::new(dimension).ok()?;
    let qualifier = CString::new(qualifier.unwrap_or("")).ok()?;
    let type_reference = CString::new(type_reference).ok()?;
    unsafe {
        let mut residual = ptr::null_mut();
        let result = (ffi.current_choices)(
            predicate.as_ptr(),
            dimension.as_ptr(),
            qualifier.as_ptr(),
            type_reference.as_ptr(),
            &mut residual,
        );
        if !residual.is_null() {
            if let Some(text) = c_str_to_string(residual) {
                filters.push(text);
            }
            (ffi.free_string)(residual);
        }
        let choices = c_str_to_string(result);
        if !result.is_null() {
            (ffi.free_string)(result);
        }
        choices
    }
}

pub struct CurrentReference {
    pub dimension: String,
    pub start_pos: usize,
    pub end_pos: usize,
}

/// None means the native grammar is unavailable. Native parse errors remain
/// errors instead of being reinterpreted by the compatibility scanner.
pub fn find_current_references(expression: &str) -> Option<Result<Vec<CurrentReference>, String>> {
    let ffi = parser_ffi()?;
    if let Err(err) = check_u32_len(expression) {
        return Some(Err(err));
    }
    let expression_c = match CString::new(expression) {
        Ok(expression) => expression,
        Err(error) => return Some(Err(error.to_string())),
    };
    unsafe {
        let list = (ffi.find_current_references)(expression_c.as_ptr());
        if list.is_null() {
            return None;
        }
        let result = if !(*list).error.is_null() {
            Err(CStr::from_ptr((*list).error).to_string_lossy().into_owned())
        } else if (*list).count > 0 && (*list).references.is_null() {
            Err("Parser FFI returned null current references array with nonzero count".to_string())
        } else {
            let mut references = Vec::with_capacity((*list).count);
            let mut parse_err = None;
            for index in 0..(*list).count {
                let reference = &*(*list).references.add(index);
                match c_str_to_string_strict(reference.dimension) {
                    Ok(Some(dimension)) => references.push(CurrentReference {
                        dimension,
                        start_pos: reference.start_pos as usize,
                        end_pos: reference.end_pos as usize,
                    }),
                    Ok(None) => {
                        parse_err = Some("Parser FFI returned null CURRENT dimension".to_string());
                        break;
                    }
                    Err(err) => {
                        parse_err = Some(err);
                        break;
                    }
                }
            }
            match parse_err {
                Some(err) => Err(err),
                None => Ok(references),
            }
        };
        (ffi.free_current_references)(list);
        Some(result)
    }
}

/// A measure's defining view column, reached through CTEs or derived tables.
#[derive(Debug, Clone)]
pub struct MeasureOrigin {
    pub reference: String,
    /// Set when a relation on the path removed rows. A lowering that recomputes
    /// from the defining view cannot honor that removal and must report this.
    pub row_loss: Option<String>,
}

pub fn resolve_measure_reference(
    relation: &str,
    column: &str,
) -> Option<Result<MeasureOrigin, String>> {
    let ffi = parser_ffi()?;
    let relation = match CString::new(relation) {
        Ok(v) => v,
        Err(e) => return Some(Err(format!("Invalid relation name: {e}"))),
    };
    let column = match CString::new(column) {
        Ok(v) => v,
        Err(e) => return Some(Err(format!("Invalid column name: {e}"))),
    };
    let bindings = match QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|query| {
                CString::new(query.as_str()).map_err(|e| format!("Invalid binding CTE SQL: {e}"))
            })
            .collect::<Result<Vec<_>, String>>()
    }) {
        Ok(b) => b,
        Err(e) => return Some(Err(e)),
    };
    let queries: Vec<_> = bindings.iter().map(|query| query.as_ptr()).collect();
    unsafe {
        let mut error = ptr::null_mut();
        let result = (ffi.resolve_measure_reference)(
            relation.as_ptr(),
            column.as_ptr(),
            slice_ptr_or_null(&queries),
            queries.len(),
            &mut error,
        );
        if result.is_null() && error.is_null() {
            return None;
        }
        if !result.is_null() && !error.is_null() {
            let reference = c_str_to_string_strict(result);
            let row_loss = CStr::from_ptr(error).to_string_lossy().into_owned();
            (ffi.free_string)(result);
            (ffi.free_string)(error);
            return Some(reference.and_then(|opt| {
                opt.ok_or_else(|| "Empty measure reference".to_string())
                    .map(|reference| MeasureOrigin {
                        reference,
                        row_loss: Some(row_loss),
                    })
            }));
        }
        Some(
            owned_rewrite_result(ffi, result, error).map(|reference| MeasureOrigin {
                reference,
                row_loss: None,
            }),
        )
    }
}

unsafe fn owned_rewrite_result(
    ffi: &ParserFfiVtable,
    result: *mut c_char,
    error: *mut c_char,
) -> Result<String, String> {
    if !error.is_null() {
        let message = CStr::from_ptr(error).to_string_lossy().into_owned();
        (ffi.free_string)(error);
        if !result.is_null() {
            (ffi.free_string)(result);
        }
        return Err(message);
    }
    if result.is_null() {
        return Err("Native aggregate rewrite is unavailable".to_string());
    }
    let sql = c_str_to_string_strict(result);
    (ffi.free_string)(result);
    match sql {
        Ok(Some(sql)) => Ok(sql),
        Ok(None) => Err("Native aggregate rewrite returned null".to_string()),
        Err(err) => Err(err),
    }
}

pub fn decorate_measure(
    expression: &str,
    call_sql: &str,
    dimensions: &std::collections::HashMap<String, String>,
    qualifiers: &[String],
    split_formula: bool,
) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Native aggregate rewrite is unavailable".to_string());
    };
    let string = |value: &str| CString::new(value).map_err(|error| error.to_string());
    let expression = string(expression)?;
    let call_sql = string(call_sql)?;
    let entries: Vec<_> = dimensions.iter().collect();
    let names = entries
        .iter()
        .map(|(name, _)| string(name))
        .collect::<Result<Vec<_>, _>>()?;
    let values = entries
        .iter()
        .map(|(_, value)| string(value))
        .collect::<Result<Vec<_>, _>>()?;
    let qualifiers = qualifiers
        .iter()
        .map(|value| string(value))
        .collect::<Result<Vec<_>, _>>()?;
    let names: Vec<_> = names.iter().map(|value| value.as_ptr()).collect();
    let values: Vec<_> = values.iter().map(|value| value.as_ptr()).collect();
    let qualifier_ptrs: Vec<_> = qualifiers.iter().map(|value| value.as_ptr()).collect();
    let binding_strings = QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|query| string(query))
            .collect::<Result<Vec<_>, _>>()
    })?;
    let binding_queries: Vec<_> = binding_strings.iter().map(|query| query.as_ptr()).collect();
    unsafe {
        let mut error = ptr::null_mut();
        let result = (ffi.decorate_measure)(
            expression.as_ptr(),
            call_sql.as_ptr(),
            split_formula,
            slice_ptr_or_null(&names),
            slice_ptr_or_null(&values),
            names.len(),
            slice_ptr_or_null(&qualifier_ptrs),
            qualifier_ptrs.len(),
            slice_ptr_or_null(&binding_queries),
            binding_queries.len(),
            &mut error,
        );
        owned_rewrite_result(ffi, result, error)
    }
}

pub fn window_marker(call_sql: &str, marker: &str, split_formula: bool) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Native window rewrite is unavailable".to_string());
    };
    let call_sql = CString::new(call_sql).map_err(|error| error.to_string())?;
    let marker = CString::new(marker).map_err(|error| error.to_string())?;
    unsafe {
        let mut error = ptr::null_mut();
        let result = (ffi.window_marker)(
            call_sql.as_ptr(),
            marker.as_ptr(),
            split_formula,
            &mut error,
        );
        owned_rewrite_result(ffi, result, error)
    }
}

pub fn rewrite_measure_windows(
    sql: &str,
    sources: &[WindowSource],
    calls: &[WindowCall],
) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Native window rewrite is unavailable".to_string());
    };
    let string = |value: &str| CString::new(value).map_err(|error| error.to_string());
    let sql = string(sql)?;
    struct SourceStrings {
        key: CString,
        relation: CString,
        alias: CString,
        query: CString,
        names: Vec<CString>,
        expressions: Vec<CString>,
    }
    let cte_strings = QUERY_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|name| string(name))
            .collect::<Result<Vec<_>, _>>()
    })?;
    let cte_names: Vec<_> = cte_strings.iter().map(|name| name.as_ptr()).collect();
    let binding_strings = QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|query| string(query))
            .collect::<Result<Vec<_>, _>>()
    })?;
    let binding_queries: Vec<_> = binding_strings.iter().map(|query| query.as_ptr()).collect();
    let mut source_strings = Vec::new();
    for source in sources {
        let entries: Vec<_> = source.dimensions.iter().collect();
        source_strings.push(SourceStrings {
            key: string(&source.key)?,
            relation: string(&source.relation_name)?,
            alias: string(&source.alias)?,
            query: string(&source.clean_select_sql)?,
            names: entries
                .iter()
                .map(|(name, _)| string(name))
                .collect::<Result<_, _>>()?,
            expressions: entries
                .iter()
                .map(|(_, expression)| string(expression))
                .collect::<Result<_, _>>()?,
        });
    }
    let dimension_names: Vec<Vec<_>> = source_strings
        .iter()
        .map(|source| source.names.iter().map(|name| name.as_ptr()).collect())
        .collect();
    let dimension_expressions: Vec<Vec<_>> = source_strings
        .iter()
        .map(|source| {
            source
                .expressions
                .iter()
                .map(|expression| expression.as_ptr())
                .collect()
        })
        .collect();
    let source_info: Vec<_> = source_strings
        .iter()
        .enumerate()
        .map(|(index, source)| YardstickWindowSource {
            key: source.key.as_ptr(),
            relation_name: source.relation.as_ptr(),
            alias: source.alias.as_ptr(),
            clean_select_sql: source.query.as_ptr(),
            grouped: sources[index].grouped,
            dimension_names: slice_ptr_or_null(&dimension_names[index]),
            dimension_expressions: slice_ptr_or_null(&dimension_expressions[index]),
            dimension_count: source.names.len(),
        })
        .collect();
    struct CallStrings {
        marker: CString,
        source: CString,
        expression: CString,
        dimensions: Vec<CString>,
        values: Vec<CString>,
    }
    let mut call_strings = Vec::new();
    for call in calls {
        call_strings.push(CallStrings {
            marker: string(&call.marker_name)?,
            source: string(&call.source_key)?,
            expression: string(&call.expression_sql)?,
            dimensions: call
                .modifiers
                .iter()
                .map(|modifier| string(modifier.dimension.as_deref().unwrap_or("")))
                .collect::<Result<_, _>>()?,
            values: call
                .modifiers
                .iter()
                .map(|modifier| string(modifier.value.as_deref().unwrap_or("")))
                .collect::<Result<_, _>>()?,
        });
    }
    let modifiers: Vec<Vec<_>> = calls
        .iter()
        .zip(&call_strings)
        .map(|(call, strings)| {
            call.modifiers
                .iter()
                .enumerate()
                .map(|(index, modifier)| YardstickAtModifier {
                    at_type: YardstickAtType::from(modifier.modifier_type.clone()) as u32,
                    dimension: strings.dimensions[index].as_ptr(),
                    value: strings.values[index].as_ptr(),
                })
                .collect()
        })
        .collect();
    let call_info: Vec<_> = call_strings
        .iter()
        .enumerate()
        .map(|(index, call)| YardstickWindowCall {
            marker_name: call.marker.as_ptr(),
            source_key: call.source.as_ptr(),
            expression_sql: call.expression.as_ptr(),
            modifiers: slice_ptr_or_null(&modifiers[index]),
            modifier_count: modifiers[index].len(),
        })
        .collect();
    unsafe {
        let mut error = ptr::null_mut();
        let result = (ffi.rewrite_measure_windows)(
            sql.as_ptr(),
            slice_ptr_or_null(&source_info),
            source_info.len(),
            slice_ptr_or_null(&call_info),
            call_info.len(),
            slice_ptr_or_null(&cte_names),
            cte_names.len(),
            slice_ptr_or_null(&binding_queries),
            binding_queries.len(),
            &mut error,
        );
        owned_rewrite_result(ffi, result, error)
    }
}

// =============================================================================
// Safe Rust wrapper types
// =============================================================================

/// AT modifier type (safe Rust enum)
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AtType {
    None,
    AllGlobal,
    AllDim,
    Set,
    Where,
    Visible,
    SetIn,
}

impl From<YardstickAtType> for AtType {
    fn from(c_type: YardstickAtType) -> Self {
        match c_type {
            YardstickAtType::None => AtType::None,
            YardstickAtType::AllGlobal => AtType::AllGlobal,
            YardstickAtType::AllDim => AtType::AllDim,
            YardstickAtType::Set => AtType::Set,
            YardstickAtType::SetIn => AtType::SetIn,
            YardstickAtType::Where => AtType::Where,
            YardstickAtType::Visible => AtType::Visible,
        }
    }
}

impl From<AtType> for YardstickAtType {
    fn from(rust_type: AtType) -> Self {
        match rust_type {
            AtType::None => YardstickAtType::None,
            AtType::AllGlobal => YardstickAtType::AllGlobal,
            AtType::AllDim => YardstickAtType::AllDim,
            AtType::Set => YardstickAtType::Set,
            AtType::SetIn => YardstickAtType::SetIn,
            AtType::Where => YardstickAtType::Where,
            AtType::Visible => YardstickAtType::Visible,
        }
    }
}

/// Safe wrapper for AT modifier
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AtModifier {
    pub modifier_type: AtType,
    pub dimension: Option<String>,
    pub value: Option<String>,
}

impl AtModifier {
    /// Create an ALL (global total) modifier
    pub fn all_global() -> Self {
        Self {
            modifier_type: AtType::AllGlobal,
            dimension: None,
            value: None,
        }
    }

    /// Create an ALL dimension modifier
    pub fn all_dim(dimension: impl Into<String>) -> Self {
        Self {
            modifier_type: AtType::AllDim,
            dimension: Some(dimension.into()),
            value: None,
        }
    }

    /// Create a SET modifier
    pub fn set(dimension: impl Into<String>, value: impl Into<String>) -> Self {
        Self {
            modifier_type: AtType::Set,
            dimension: Some(dimension.into()),
            value: Some(value.into()),
        }
    }

    /// Create a WHERE modifier
    pub fn where_clause(condition: impl Into<String>) -> Self {
        Self {
            modifier_type: AtType::Where,
            dimension: None,
            value: Some(condition.into()),
        }
    }

    /// Create a VISIBLE modifier
    pub fn visible() -> Self {
        Self {
            modifier_type: AtType::Visible,
            dimension: None,
            value: None,
        }
    }
}

/// Safe wrapper for aggregate call information
#[derive(Debug, Clone)]
pub struct AggregateCall {
    pub measure_name: String,
    pub start_pos: u32,
    pub end_pos: u32,
    pub modifiers: Vec<AtModifier>,
    pub call_sql: Option<String>,
    pub is_window: bool,
    pub has_decorations: bool,
    pub export_state: bool,
    pub argument_start: u32,
}

/// Safe wrapper for SELECT item information
#[derive(Debug, Clone)]
pub struct SelectItem {
    pub expression_sql: String,
    pub alias: Option<String>,
    pub start_pos: u32,
    pub end_pos: u32,
    pub is_aggregate: bool,
    pub is_star: bool,
    pub is_measure_ref: bool,
    pub parameter_scalar: bool,
    pub contains_subquery: bool,
    pub contains_window: bool,
    pub reference_column: Option<String>,
    pub reference_qualifier: Option<String>,
    pub subquery_dimensions: Vec<String>,
}

/// Safe wrapper for table reference information
#[derive(Debug, Clone)]
pub struct TableRef {
    pub table_name: String,
    pub alias: Option<String>,
    pub is_subquery: bool,
}

/// Safe wrapper for a native shorthand operand.
#[derive(Debug, Clone)]
pub struct MeasureReference {
    pub column: String,
    pub qualifier: Option<String>,
    pub start_pos: u32,
    pub end_pos: u32,
    pub replacement: Option<String>,
    pub in_where: bool,
    pub star: bool,
    pub expand_alias: bool,
    pub outer_capture: bool,
    pub lambda_start: u32,
    pub lambda_end: u32,
    pub volatile_start: u32,
    pub volatile_end: u32,
}

/// Safe wrapper for SELECT clause information
#[derive(Debug, Clone, Default)]
pub struct SelectInfo {
    pub items: Vec<SelectItem>,
    pub tables: Vec<TableRef>,
    pub primary_table: Option<String>,
    pub group_by_cols: Vec<String>,
    pub has_group_by: bool,
    pub group_by_all: bool,
    pub has_aggregate: bool,
    pub where_clause: Option<String>,
    pub native_parsed: bool,
    pub at_references: Vec<MeasureReference>,
    pub measure_binding_error: Option<String>,
    pub has_join: bool,
    pub has_sample: bool,
    pub join_columns: std::collections::HashMap<String, String>,
    pub join_equalities: std::collections::HashMap<(String, String), Option<String>>,
    pub join_alias_sql: Option<String>,
    pub expands_rows: bool,
    pub needs_projection: bool,
    pub volatile_projection: bool,
    pub replay_query_sql: Option<String>,
    pub replay_reserved_names: Vec<String>,
    pub expanded_group_sql: Option<String>,
}

/// Safe wrapper for expression information
#[derive(Debug, Clone)]
pub struct ExpressionInfo {
    pub sql: String,
    pub aggregate_func: Option<String>,
    pub inner_expr: Option<String>,
    pub is_aggregate: bool,
    pub is_identifier: bool,
    /// Syntactic independence from column references and subqueries, not foldability.
    pub is_scalar: bool,
    pub argument_count: usize,
}

/// Safe wrapper for measure definition
#[derive(Debug, Clone)]
pub struct MeasureDef {
    pub column_name: String,
    pub expression: String,
    pub aggregate_func: Option<String>,
    pub is_derived: bool,
    pub expr_start: u32,
    pub name_end: u32,
    pub alias_sql: String,
}

/// Safe wrapper for CREATE VIEW info
#[derive(Debug, Clone)]
pub struct CreateViewInfo {
    pub is_measure_view: bool,
    pub view_name: Option<String>,
    pub clean_sql: Option<String>,
    pub measures: Vec<MeasureDef>,
    pub native_parsed: bool,
    pub error: Option<String>,
    pub metadata_query_sql: Option<String>,
    pub inherited_query_sql: Option<String>,
    pub inherited_fact_id: Option<String>,
}

/// Replacement operation (safe Rust type)
#[derive(Debug, Clone)]
pub struct Replacement {
    pub start_pos: u32,
    pub end_pos: u32,
    pub replacement: String,
}

// =============================================================================
// Helper functions
// =============================================================================

/// Convert C string to Rust Option<String>
///
/// # Safety
/// Caller must ensure ptr is valid or null
unsafe fn c_str_to_string(ptr: *const c_char) -> Option<String> {
    if ptr.is_null() {
        None
    } else {
        CStr::from_ptr(ptr).to_str().ok().map(|s| s.to_string())
    }
}

/// Convert C string to Rust Result<Option<String>, String>, failing on invalid UTF-8.
///
/// # Safety
/// Caller must ensure ptr is valid or null
unsafe fn c_str_to_string_strict(ptr: *const c_char) -> Result<Option<String>, String> {
    if ptr.is_null() {
        Ok(None)
    } else {
        CStr::from_ptr(ptr)
            .to_str()
            .map(|s| Some(s.to_string()))
            .map_err(|e| format!("Invalid UTF-8 returned by parser FFI: {e}"))
    }
}

/// Convert C error string to Rust String (lossy so error diagnostics are never dropped).
///
/// # Safety
/// Caller must ensure ptr is valid and non-null
unsafe fn c_err_to_string(ptr: *const c_char) -> String {
    CStr::from_ptr(ptr).to_string_lossy().into_owned()
}

// =============================================================================
// Safe wrapper functions that call C++ via FFI
// =============================================================================

/// Find all AGGREGATE() calls in SQL using DuckDB's parser.
///
/// This calls the C++ implementation which uses DuckDB's native parser
/// to find AGGREGATE() function calls and their AT modifiers.
///
/// # Example
/// ```ignore
/// let calls = find_aggregates("SELECT AGGREGATE(revenue) AT (ALL) FROM sales")?;
/// assert_eq!(calls.len(), 1);
/// assert_eq!(calls[0].measure_name, "revenue");
/// ```
pub fn find_aggregates(sql: &str) -> Result<Vec<AggregateCall>, String> {
    find_aggregates_with_source(sql)
        .map(|(calls, _)| calls)
        .map_err(|error| error.message)
}

#[derive(Debug)]
pub(crate) struct AggregateParseError {
    pub message: String,
    pub native_parsed: bool,
}

impl AggregateParseError {
    fn compatibility(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
            native_parsed: false,
        }
    }
}

pub(crate) fn find_aggregates_with_source(
    sql: &str,
) -> Result<(Vec<AggregateCall>, bool), AggregateParseError> {
    let Some(ffi) = parser_ffi() else {
        return Err(AggregateParseError::compatibility(
            "Parser FFI not initialized",
        ));
    };
    check_u32_len(sql).map_err(AggregateParseError::compatibility)?;
    let c_sql = CString::new(sql)
        .map_err(|e| AggregateParseError::compatibility(format!("Invalid SQL string: {e}")))?;

    unsafe {
        let list_ptr = (ffi.find_aggregates)(c_sql.as_ptr());
        if list_ptr.is_null() {
            return Err(AggregateParseError::compatibility("Failed to parse SQL"));
        }

        let list = &*list_ptr;

        // Check for error
        if !list.error.is_null() {
            let error = AggregateParseError {
                message: c_err_to_string(list.error),
                native_parsed: list.native_parsed,
            };
            (ffi.free_aggregate_list)(list_ptr);
            return Err(error);
        }

        if list.count > 0 && list.calls.is_null() {
            let native_parsed = list.native_parsed;
            (ffi.free_aggregate_list)(list_ptr);
            return Err(AggregateParseError {
                message: "Parser FFI returned null aggregate calls array with nonzero count"
                    .to_string(),
                native_parsed,
            });
        }

        // Convert calls to Rust types
        let mut result = Vec::with_capacity(list.count);
        let native_parsed = list.native_parsed;

        for i in 0..list.count {
            let call = &*list.calls.add(i);

            let measure_name = match c_str_to_string_strict(call.measure_name) {
                Ok(opt) => opt.unwrap_or_default(),
                Err(message) => {
                    (ffi.free_aggregate_list)(list_ptr);
                    return Err(AggregateParseError {
                        message,
                        native_parsed,
                    });
                }
            };

            if call.modifier_count > 0 && call.modifiers.is_null() {
                (ffi.free_aggregate_list)(list_ptr);
                return Err(AggregateParseError {
                    message: "Parser FFI returned null modifiers array with nonzero count"
                        .to_string(),
                    native_parsed,
                });
            }

            // Convert modifiers with validated discriminant conversion (no UB on invalid enum values)
            let mut modifiers = Vec::with_capacity(call.modifier_count);
            for j in 0..call.modifier_count {
                let mod_ptr = call.modifiers.add(j);
                let modifier = &*mod_ptr;
                let at_type = match YardstickAtType::try_from(modifier.at_type) {
                    Ok(t) => t,
                    Err(raw) => {
                        (ffi.free_aggregate_list)(list_ptr);
                        return Err(AggregateParseError {
                            message: format!("Parser FFI returned invalid AT modifier type: {raw}"),
                            native_parsed,
                        });
                    }
                };
                let dimension = match c_str_to_string_strict(modifier.dimension) {
                    Ok(v) => v,
                    Err(message) => {
                        (ffi.free_aggregate_list)(list_ptr);
                        return Err(AggregateParseError {
                            message,
                            native_parsed,
                        });
                    }
                };
                let value = match c_str_to_string_strict(modifier.value) {
                    Ok(v) => v,
                    Err(message) => {
                        (ffi.free_aggregate_list)(list_ptr);
                        return Err(AggregateParseError {
                            message,
                            native_parsed,
                        });
                    }
                };

                modifiers.push(AtModifier {
                    modifier_type: at_type.into(),
                    dimension,
                    value,
                });
            }

            let call_sql = match c_str_to_string_strict(call.call_sql) {
                Ok(v) => v,
                Err(message) => {
                    (ffi.free_aggregate_list)(list_ptr);
                    return Err(AggregateParseError {
                        message,
                        native_parsed,
                    });
                }
            };

            result.push(AggregateCall {
                measure_name,
                start_pos: call.start_pos,
                end_pos: call.end_pos,
                modifiers,
                call_sql,
                is_window: call.is_window,
                has_decorations: call.has_decorations,
                export_state: call.export_state,
                argument_start: call.argument_start,
            });
        }

        (ffi.free_aggregate_list)(list_ptr);
        Ok((result, native_parsed))
    }
}

/// Parse SELECT statement and extract structure using DuckDB's parser.
///
/// Returns detailed information about SELECT items, tables, GROUP BY, and WHERE clauses.
///
/// # Example
/// ```ignore
/// let info = parse_select("SELECT region, SUM(amount) FROM sales GROUP BY region")?;
/// assert_eq!(info.items.len(), 2);
/// assert!(info.has_group_by);
/// ```
pub fn parse_select(sql: &str) -> Result<SelectInfo, String> {
    parse_select_info(sql, false)
}

pub fn parse_select_info(sql: &str, fact_projection: bool) -> Result<SelectInfo, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    check_u32_len(sql)?;
    let c_sql = CString::new(sql).map_err(|e| format!("Invalid SQL string: {e}"))?;
    let bindings = QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|query| {
                CString::new(query.as_str()).map_err(|e| format!("Invalid binding CTE SQL: {e}"))
            })
            .collect::<Result<Vec<_>, String>>()
    })?;
    let queries: Vec<_> = bindings.iter().map(|query| query.as_ptr()).collect();

    unsafe {
        let info_ptr = (ffi.parse_select)(
            c_sql.as_ptr(),
            slice_ptr_or_null(&queries),
            queries.len(),
            fact_projection,
        );
        if info_ptr.is_null() {
            return Err("Failed to parse SELECT".to_string());
        }

        struct SelectInfoGuard<'a>(&'a ParserFfiVtable, *mut YardstickSelectInfo);
        impl Drop for SelectInfoGuard<'_> {
            fn drop(&mut self) {
                unsafe {
                    (self.0.free_select_info)(self.1);
                }
            }
        }
        let _guard = SelectInfoGuard(ffi, info_ptr);
        let info = &*info_ptr;

        // Check for error
        if !info.error.is_null() {
            return Err(c_err_to_string(info.error));
        }

        if info.item_count > 0 && info.items.is_null() {
            return Err("Parser FFI returned null items array with nonzero count".to_string());
        }
        if info.table_count > 0 && info.tables.is_null() {
            return Err("Parser FFI returned null tables array with nonzero count".to_string());
        }
        if info.group_by_count > 0 && info.group_by_cols.is_null() {
            return Err(
                "Parser FFI returned null group_by_cols array with nonzero count".to_string(),
            );
        }
        if info.at_reference_count > 0 && info.at_references.is_null() {
            return Err(
                "Parser FFI returned null at_references array with nonzero count".to_string(),
            );
        }
        if info.replay_reserved_count > 0 && info.replay_reserved_names.is_null() {
            return Err(
                "Parser FFI returned null replay_reserved_names array with nonzero count"
                    .to_string(),
            );
        }
        if info.join_name_count > 0
            && (info.join_names.is_null() || info.join_expressions.is_null())
        {
            return Err(
                "Parser FFI returned null join_names/join_expressions array with nonzero count"
                    .to_string(),
            );
        }
        if info.join_equality_count > 0 && info.join_equalities.is_null() {
            return Err(
                "Parser FFI returned null join_equalities array with nonzero count".to_string(),
            );
        }

        // Convert items
        let mut items = Vec::with_capacity(info.item_count);
        for i in 0..info.item_count {
            let item = &*info.items.add(i);
            if item.subquery_dimension_count > 0 && item.subquery_dimensions.is_null() {
                return Err(
                    "Parser FFI returned null subquery_dimensions array with nonzero count"
                        .to_string(),
                );
            }
            let mut subquery_dimensions = Vec::with_capacity(item.subquery_dimension_count);
            for j in 0..item.subquery_dimension_count {
                if let Some(dim) = c_str_to_string_strict(*item.subquery_dimensions.add(j))? {
                    subquery_dimensions.push(dim);
                }
            }
            items.push(SelectItem {
                expression_sql: c_str_to_string_strict(item.expression_sql)?.unwrap_or_default(),
                alias: c_str_to_string_strict(item.alias)?,
                start_pos: item.start_pos,
                end_pos: item.end_pos,
                is_aggregate: item.is_aggregate,
                is_star: item.is_star,
                is_measure_ref: item.is_measure_ref,
                parameter_scalar: item.parameter_scalar,
                contains_subquery: item.contains_subquery,
                contains_window: item.contains_window,
                reference_column: c_str_to_string_strict(item.reference_column)?,
                reference_qualifier: c_str_to_string_strict(item.reference_qualifier)?,
                subquery_dimensions,
            });
        }

        // Convert tables
        let mut tables = Vec::with_capacity(info.table_count);
        for i in 0..info.table_count {
            let table = &*info.tables.add(i);
            let table_name = c_str_to_string_strict(table.table_name)?.unwrap_or_default();
            let inherited_cte = info.native_parsed
                && !table.schema_qualified
                && QUERY_CTES.with(|ctes| {
                    ctes.borrow()
                        .iter()
                        .any(|cte| cte.eq_ignore_ascii_case(&table_name))
                });
            tables.push(TableRef {
                table_name,
                alias: c_str_to_string_strict(table.alias)?,
                is_subquery: table.is_subquery || inherited_cte,
            });
        }

        // Convert GROUP BY columns
        let mut group_by_cols = Vec::with_capacity(info.group_by_count);
        for i in 0..info.group_by_count {
            let col_ptr = *info.group_by_cols.add(i);
            if let Some(col) = c_str_to_string_strict(col_ptr)? {
                group_by_cols.push(col);
            }
        }

        let mut at_references = Vec::with_capacity(info.at_reference_count);
        for i in 0..info.at_reference_count {
            let reference = &*info.at_references.add(i);
            at_references.push(MeasureReference {
                column: c_str_to_string_strict(reference.column)?.unwrap_or_default(),
                qualifier: c_str_to_string_strict(reference.qualifier)?,
                start_pos: reference.start_pos,
                end_pos: reference.end_pos,
                replacement: c_str_to_string_strict(reference.replacement)?,
                in_where: reference.in_where,
                star: reference.star,
                expand_alias: reference.expand_alias,
                outer_capture: reference.outer_capture,
                lambda_start: reference.lambda_start,
                lambda_end: reference.lambda_end,
                volatile_start: reference.volatile_start,
                volatile_end: reference.volatile_end,
            });
        }

        let mut replay_reserved_names = Vec::with_capacity(info.replay_reserved_count);
        for i in 0..info.replay_reserved_count {
            if let Some(name) = c_str_to_string_strict(*info.replay_reserved_names.add(i))? {
                replay_reserved_names.push(name);
            }
        }

        let mut join_columns = std::collections::HashMap::with_capacity(info.join_name_count);
        for i in 0..info.join_name_count {
            if let (Some(name), Some(expr)) = (
                c_str_to_string_strict(*info.join_names.add(i))?,
                c_str_to_string_strict(*info.join_expressions.add(i))?,
            ) {
                join_columns.insert(name, expr);
            }
        }

        let mut join_equalities =
            std::collections::HashMap::with_capacity(info.join_equality_count);
        for i in 0..info.join_equality_count {
            let pair = &*info.join_equalities.add(i);
            if let (Some(source), Some(outer_key)) = (
                c_str_to_string_strict(pair.source)?,
                c_str_to_string_strict(pair.outer_key)?,
            ) {
                let inner_key = c_str_to_string_strict(pair.inner_key)?;
                join_equalities.insert((source, outer_key), inner_key);
            }
        }

        let result = SelectInfo {
            items,
            tables,
            primary_table: c_str_to_string_strict(info.primary_table)?,
            group_by_cols,
            has_group_by: info.has_group_by,
            group_by_all: info.group_by_all,
            has_aggregate: info.has_aggregate,
            where_clause: c_str_to_string_strict(info.where_clause)?,
            native_parsed: info.native_parsed,
            at_references,
            measure_binding_error: if info.measure_binding_error.is_null() {
                None
            } else {
                Some(c_err_to_string(info.measure_binding_error))
            },
            has_join: info.has_join,
            join_alias_sql: c_str_to_string_strict(info.join_alias_sql)?,
            has_sample: info.has_sample,
            expands_rows: info.expands_rows,
            needs_projection: info.needs_projection,
            volatile_projection: info.volatile_projection,
            replay_query_sql: c_str_to_string_strict(info.replay_query_sql)?,
            expanded_group_sql: c_str_to_string_strict(info.expanded_group_sql)?,
            replay_reserved_names,
            join_columns,
            join_equalities,
        };

        Ok(result)
    }
}

/// Parse a single SQL expression using DuckDB's parser.
///
/// # Example
/// ```ignore
/// let info = parse_expression("SUM(amount)")?;
/// assert!(info.is_aggregate);
/// assert_eq!(info.aggregate_func, Some("SUM".to_string()));
/// ```
pub fn parse_expression(expr: &str) -> Result<ExpressionInfo, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    let c_expr = CString::new(expr).map_err(|e| format!("Invalid expression string: {e}"))?;

    unsafe {
        let info_ptr = (ffi.parse_expression)(c_expr.as_ptr());
        if info_ptr.is_null() {
            return Err("Failed to parse expression".to_string());
        }

        struct ExprInfoGuard<'a>(&'a ParserFfiVtable, *mut YardstickExpressionInfo);
        impl Drop for ExprInfoGuard<'_> {
            fn drop(&mut self) {
                unsafe {
                    (self.0.free_expression_info)(self.1);
                }
            }
        }
        let _guard = ExprInfoGuard(ffi, info_ptr);
        let info = &*info_ptr;

        // Check for error
        if !info.error.is_null() {
            return Err(c_err_to_string(info.error));
        }

        let result = ExpressionInfo {
            sql: c_str_to_string_strict(info.sql)?.unwrap_or_default(),
            aggregate_func: c_str_to_string_strict(info.aggregate_func)?,
            inner_expr: c_str_to_string_strict(info.inner_expr)?,
            is_aggregate: info.is_aggregate,
            is_identifier: info.is_identifier,
            is_scalar: info.is_scalar,
            argument_count: info.argument_count,
        };

        Ok(result)
    }
}

/// Parse CREATE VIEW with AS MEASURE syntax using DuckDB's parser.
///
/// # Example
/// ```ignore
/// let info = parse_create_view("CREATE VIEW metrics AS SELECT SUM(amount) AS MEASURE revenue FROM sales")?;
/// ```
pub fn parse_create_view(sql: &str) -> Result<CreateViewInfo, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    check_u32_len(sql)?;
    let c_sql = CString::new(sql).map_err(|e| format!("Invalid SQL string: {e}"))?;

    unsafe {
        let info_ptr = (ffi.parse_create_view)(c_sql.as_ptr());
        if info_ptr.is_null() {
            return Err("Failed to parse CREATE VIEW".to_string());
        }

        struct CreateViewGuard<'a>(&'a ParserFfiVtable, *mut YardstickCreateViewInfo);
        impl Drop for CreateViewGuard<'_> {
            fn drop(&mut self) {
                unsafe {
                    (self.0.free_create_view_info)(self.1);
                }
            }
        }
        let _guard = CreateViewGuard(ffi, info_ptr);
        let info = &*info_ptr;

        // Check for error
        if !info.error.is_null() && !info.native_parsed {
            return Err(c_err_to_string(info.error));
        }

        if info.measure_count > 0 && info.measures.is_null() {
            return Err("Parser FFI returned null measures array with nonzero count".to_string());
        }

        // Convert measures
        let mut measures = Vec::with_capacity(info.measure_count);
        for i in 0..info.measure_count {
            let measure = &*info.measures.add(i);
            measures.push(MeasureDef {
                column_name: c_str_to_string_strict(measure.column_name)?.unwrap_or_default(),
                expression: c_str_to_string_strict(measure.expression)?.unwrap_or_default(),
                aggregate_func: c_str_to_string_strict(measure.aggregate_func)?,
                is_derived: measure.is_derived,
                expr_start: measure.expr_start,
                name_end: measure.name_end,
                alias_sql: c_str_to_string_strict(measure.alias_sql)?.unwrap_or_default(),
            });
        }

        let result = CreateViewInfo {
            is_measure_view: info.is_measure_view,
            view_name: c_str_to_string_strict(info.view_name)?,
            clean_sql: c_str_to_string_strict(info.clean_sql)?,
            measures,
            native_parsed: info.native_parsed,
            error: if info.error.is_null() {
                None
            } else {
                Some(c_err_to_string(info.error))
            },
            metadata_query_sql: c_str_to_string_strict(info.metadata_query_sql)?,
            inherited_query_sql: c_str_to_string_strict(info.inherited_query_sql)?,
            inherited_fact_id: c_str_to_string_strict(info.inherited_fact_id)?,
        };

        Ok(result)
    }
}

/// Replace a single range in SQL string.
///
/// # Example
/// ```ignore
/// let result = replace_range("SELECT foo FROM bar", 7, 10, "baz")?;
/// assert_eq!(result, "SELECT baz FROM bar");
/// ```
pub fn replace_range(sql: &str, start: u32, end: u32, replacement: &str) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    check_u32_len(sql)?;
    let c_sql = CString::new(sql).map_err(|e| format!("Invalid SQL string: {e}"))?;
    let c_replacement =
        CString::new(replacement).map_err(|e| format!("Invalid replacement string: {e}"))?;

    unsafe {
        let result_ptr = (ffi.replace_range)(c_sql.as_ptr(), start, end, c_replacement.as_ptr());
        if result_ptr.is_null() {
            return Err("Failed to replace range".to_string());
        }

        let result = c_str_to_string_strict(result_ptr);
        (ffi.free_string)(result_ptr);
        match result? {
            Some(s) => Ok(s),
            None => Err("Failed to replace range".to_string()),
        }
    }
}

/// Apply multiple replacements to SQL (handles position adjustments).
///
/// Replacements are sorted and applied from end to start so positions remain valid.
///
/// # Example
/// ```ignore
/// let replacements = vec![
///     Replacement { start_pos: 7, end_pos: 10, replacement: "baz".to_string() },
///     Replacement { start_pos: 16, end_pos: 19, replacement: "qux".to_string() },
/// ];
/// let result = apply_replacements("SELECT foo FROM bar", &replacements)?;
/// assert_eq!(result, "SELECT baz FROM qux");
/// ```
pub fn apply_replacements(sql: &str, replacements: &[Replacement]) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    check_u32_len(sql)?;
    let c_sql = CString::new(sql).map_err(|e| format!("Invalid SQL string: {e}"))?;

    if replacements.is_empty() {
        return Ok(sql.to_string());
    }

    // Convert replacements to C structs, rejecting interior NUL bytes instead of silently emptying.
    let c_replacement_strings: Vec<CString> = replacements
        .iter()
        .map(|r| {
            CString::new(r.replacement.as_str())
                .map_err(|e| format!("Invalid replacement string: {e}"))
        })
        .collect::<Result<Vec<_>, _>>()?;

    let c_replacements: Vec<YardstickReplacement> = replacements
        .iter()
        .zip(c_replacement_strings.iter())
        .map(|(r, cs)| YardstickReplacement {
            start_pos: r.start_pos,
            end_pos: r.end_pos,
            replacement: cs.as_ptr(),
        })
        .collect();

    unsafe {
        let result_ptr = (ffi.apply_replacements)(
            c_sql.as_ptr(),
            c_replacements.as_ptr(),
            c_replacements.len(),
        );

        if result_ptr.is_null() {
            return Err("Failed to apply replacements".to_string());
        }

        let result = c_str_to_string_strict(result_ptr);
        (ffi.free_string)(result_ptr);
        match result? {
            Some(s) => Ok(s),
            None => Err("Failed to apply replacements".to_string()),
        }
    }
}

pub fn qualify_expression(expr: &str, qualifier: &str) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    let expr_ptr = CString::new(expr).map_err(|e| format!("Invalid expression string: {e}"))?;
    let qualifier_ptr = CString::new(qualifier).map_err(|e| format!("Invalid qualifier: {e}"))?;

    unsafe {
        let result_ptr =
            (ffi.qualify_expression)(expr_ptr.as_ptr(), qualifier_ptr.as_ptr(), ptr::null());
        if result_ptr.is_null() {
            return Err("Failed to qualify expression".to_string());
        }
        let result = c_str_to_string_strict(result_ptr);
        (ffi.free_string)(result_ptr);
        match result? {
            Some(s) => Ok(s),
            None => Err("Failed to qualify expression".to_string()),
        }
    }
}

pub fn qualify_outer_dimension(expr: &str, qualifier: &str, dimension: &str) -> Option<String> {
    let ffi = parser_ffi()?;
    let expr = CString::new(expr).ok()?;
    let qualifier = CString::new(qualifier).ok()?;
    let dimension = CString::new(dimension).ok()?;
    unsafe {
        let result =
            (ffi.qualify_expression)(expr.as_ptr(), qualifier.as_ptr(), dimension.as_ptr());
        if result.is_null() {
            return None;
        }
        let rewritten = c_str_to_string(result);
        (ffi.free_string)(result);
        rewritten
    }
}

pub fn inline_order_by_subquery_aliases(sql: &str) -> Option<String> {
    let ffi = parser_ffi()?;
    let c_sql = CString::new(sql).ok()?;
    let bindings = QUERY_BINDING_CTES.with(|ctes| {
        ctes.borrow()
            .iter()
            .map(|query| CString::new(query.as_str()).ok())
            .collect::<Option<Vec<_>>>()
    })?;
    let queries: Vec<_> = bindings.iter().map(|query| query.as_ptr()).collect();
    unsafe {
        let result_ptr = (ffi.inline_order_by_subquery_aliases)(
            c_sql.as_ptr(),
            slice_ptr_or_null(&queries),
            queries.len(),
        );
        if result_ptr.is_null() {
            return None;
        }

        let result = c_str_to_string(result_ptr);
        (ffi.free_string)(result_ptr);
        result
    }
}

/// Expand a single AGGREGATE() call to SQL.
///
/// Generates a correlated subquery for the measure based on the aggregation function
/// and AT modifiers.
///
/// # Arguments
/// * `measure_name` - Name of the measure column
/// * `agg_func` - Aggregation function (SUM, COUNT, etc.)
/// * `modifiers` - AT modifiers to apply
/// * `table_name` - Source table name
/// * `outer_alias` - Optional alias for outer query correlation
/// * `outer_where` - Optional WHERE clause from outer query (for VISIBLE)
/// * `group_by_cols` - GROUP BY columns for correlation
pub fn expand_aggregate_call(
    measure_name: &str,
    agg_func: &str,
    modifiers: &[AtModifier],
    table_name: &str,
    outer_alias: Option<&str>,
    outer_where: Option<&str>,
    group_by_cols: &[String],
) -> Result<String, String> {
    let Some(ffi) = parser_ffi() else {
        return Err("Parser FFI not initialized".to_string());
    };
    let c_measure = CString::new(measure_name).map_err(|e| format!("Invalid measure name: {e}"))?;
    let c_agg = CString::new(agg_func).map_err(|e| format!("Invalid agg function: {e}"))?;
    let c_table = CString::new(table_name).map_err(|e| format!("Invalid table name: {e}"))?;

    let c_outer_alias = outer_alias
        .map(|s| CString::new(s).map_err(|e| format!("Invalid outer alias: {e}")))
        .transpose()?;
    let c_outer_where = outer_where
        .map(|s| CString::new(s).map_err(|e| format!("Invalid outer WHERE clause: {e}")))
        .transpose()?;

    // Convert group by columns, rejecting interior NUL bytes instead of silently dropping them.
    let c_group_by: Vec<CString> = group_by_cols
        .iter()
        .map(|s| CString::new(s.as_str()).map_err(|e| format!("Invalid GROUP BY column: {e}")))
        .collect::<Result<Vec<_>, _>>()?;
    let c_group_by_ptrs: Vec<*const c_char> = c_group_by.iter().map(|cs| cs.as_ptr()).collect();

    // Convert modifiers - need to keep dimension/value CStrings alive
    let mut mod_dims: Vec<Option<CString>> = Vec::with_capacity(modifiers.len());
    let mut mod_vals: Vec<Option<CString>> = Vec::with_capacity(modifiers.len());

    for m in modifiers {
        mod_dims.push(
            m.dimension
                .as_ref()
                .map(|s| {
                    CString::new(s.as_str()).map_err(|e| format!("Invalid modifier dimension: {e}"))
                })
                .transpose()?,
        );
        mod_vals.push(
            m.value
                .as_ref()
                .map(|s| {
                    CString::new(s.as_str()).map_err(|e| format!("Invalid modifier value: {e}"))
                })
                .transpose()?,
        );
    }

    let c_modifiers: Vec<YardstickAtModifier> = modifiers
        .iter()
        .enumerate()
        .map(|(i, m)| YardstickAtModifier {
            at_type: YardstickAtType::from(m.modifier_type.clone()) as u32,
            dimension: mod_dims[i]
                .as_ref()
                .map(|cs| cs.as_ptr())
                .unwrap_or(ptr::null()),
            value: mod_vals[i]
                .as_ref()
                .map(|cs| cs.as_ptr())
                .unwrap_or(ptr::null()),
        })
        .collect();

    unsafe {
        let result_ptr = (ffi.expand_aggregate_call)(
            c_measure.as_ptr(),
            c_agg.as_ptr(),
            slice_ptr_or_null(&c_modifiers),
            c_modifiers.len(),
            c_table.as_ptr(),
            c_outer_alias
                .as_ref()
                .map(|cs| cs.as_ptr())
                .unwrap_or(ptr::null()),
            c_outer_where
                .as_ref()
                .map(|cs| cs.as_ptr())
                .unwrap_or(ptr::null()),
            slice_ptr_or_null(&c_group_by_ptrs),
            c_group_by_ptrs.len(),
        );

        if result_ptr.is_null() {
            return Err("Failed to expand aggregate call".to_string());
        }

        let result = c_str_to_string_strict(result_ptr);
        (ffi.free_string)(result_ptr);
        match result? {
            Some(s) => Ok(s),
            None => Err("Failed to expand aggregate call".to_string()),
        }
    }
}

// =============================================================================
// Tests
// =============================================================================

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_at_modifier_constructors() {
        let all_global = AtModifier::all_global();
        assert_eq!(all_global.modifier_type, AtType::AllGlobal);
        assert!(all_global.dimension.is_none());
        assert!(all_global.value.is_none());

        let all_dim = AtModifier::all_dim("region");
        assert_eq!(all_dim.modifier_type, AtType::AllDim);
        assert_eq!(all_dim.dimension, Some("region".to_string()));

        let set_mod = AtModifier::set("year", "2024");
        assert_eq!(set_mod.modifier_type, AtType::Set);
        assert_eq!(set_mod.dimension, Some("year".to_string()));
        assert_eq!(set_mod.value, Some("2024".to_string()));

        let where_mod = AtModifier::where_clause("status = 'active'");
        assert_eq!(where_mod.modifier_type, AtType::Where);
        assert_eq!(where_mod.value, Some("status = 'active'".to_string()));

        let visible = AtModifier::visible();
        assert_eq!(visible.modifier_type, AtType::Visible);
    }

    #[test]
    fn test_at_type_conversion() {
        assert_eq!(AtType::from(YardstickAtType::None), AtType::None);
        assert_eq!(AtType::from(YardstickAtType::AllGlobal), AtType::AllGlobal);
        assert_eq!(AtType::from(YardstickAtType::AllDim), AtType::AllDim);
        assert_eq!(AtType::from(YardstickAtType::Set), AtType::Set);
        assert_eq!(AtType::from(YardstickAtType::SetIn), AtType::SetIn);
        assert_eq!(AtType::from(YardstickAtType::Where), AtType::Where);
        assert_eq!(AtType::from(YardstickAtType::Visible), AtType::Visible);

        assert_eq!(YardstickAtType::from(AtType::None), YardstickAtType::None);
        assert_eq!(
            YardstickAtType::from(AtType::AllGlobal),
            YardstickAtType::AllGlobal
        );
    }

    #[test]
    fn test_replacement_struct() {
        let replacement = Replacement {
            start_pos: 7,
            end_pos: 10,
            replacement: "baz".to_string(),
        };
        assert_eq!(replacement.start_pos, 7);
        assert_eq!(replacement.end_pos, 10);
        assert_eq!(replacement.replacement, "baz");
    }

    #[test]
    fn test_at_type_try_from_validates_raw_discriminants() {
        assert_eq!(YardstickAtType::try_from(0), Ok(YardstickAtType::None));
        assert_eq!(YardstickAtType::try_from(1), Ok(YardstickAtType::AllGlobal));
        assert_eq!(YardstickAtType::try_from(2), Ok(YardstickAtType::AllDim));
        assert_eq!(YardstickAtType::try_from(3), Ok(YardstickAtType::Set));
        assert_eq!(YardstickAtType::try_from(4), Ok(YardstickAtType::Where));
        assert_eq!(YardstickAtType::try_from(5), Ok(YardstickAtType::Visible));
        assert_eq!(YardstickAtType::try_from(6), Ok(YardstickAtType::SetIn));
        assert_eq!(YardstickAtType::try_from(7), Err(7));
        assert_eq!(YardstickAtType::try_from(0xdead_beef), Err(0xdead_beef));
        assert_eq!(YardstickAtType::try_from(u32::MAX), Err(u32::MAX));
    }

    #[test]
    fn test_slice_ptr_or_null_avoids_dangling_empty_pointers() {
        let empty: &[u8] = &[];
        assert!(slice_ptr_or_null(empty).is_null());
        let nonempty: &[u8] = &[1, 2, 3];
        assert_eq!(slice_ptr_or_null(nonempty), nonempty.as_ptr());
    }

    #[test]
    fn test_init_parser_ffi_rejects_partial_or_null_callbacks() {
        yardstick_init_parser_ffi(
            None, None, None, None, None, None, None, None, None, None, None, None, None, None,
            None, None, None, None, None, None, None, None, None, None, None, None,
        );
        assert!(!is_initialized());
        assert!(find_aggregates("SELECT 1").is_err());
        assert!(parse_select("SELECT 1").is_err());
        assert!(parse_expression("1").is_err());
        assert!(check_u32_len("SELECT 1").is_ok());
    }

    // Note: The following tests require the C++ library to be linked.
    // They are marked as ignore for unit testing but can be run with integration tests.

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_find_aggregates_simple() {
        let calls = find_aggregates("SELECT AGGREGATE(revenue) FROM sales").unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].measure_name, "revenue");
        assert!(calls[0].modifiers.is_empty());
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_find_aggregates_with_at() {
        let calls = find_aggregates("SELECT AGGREGATE(revenue) AT (ALL) FROM sales").unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].modifiers.len(), 1);
        assert_eq!(calls[0].modifiers[0].modifier_type, AtType::AllGlobal);
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_find_aggregates_with_comments_in_at_chain() {
        let sql = "SELECT AGGREGATE(revenue) /* keep */ AT (ALL) FROM sales";
        let calls = find_aggregates(sql).unwrap();
        assert_eq!(calls.len(), 1);
        let call = &calls[0];
        assert_eq!(
            &sql[call.start_pos as usize..call.end_pos as usize],
            "AGGREGATE(revenue) /* keep */ AT (ALL)"
        );
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_parse_select() {
        let info = parse_select("SELECT region, SUM(amount) FROM sales GROUP BY region").unwrap();
        assert_eq!(info.items.len(), 2);
        assert_eq!(info.tables.len(), 1);
        assert!(info.has_group_by);
        assert!(!info.group_by_all);
        assert_eq!(info.group_by_cols.len(), 1);
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_parse_select_item_positions_ignore_comment_tokens() {
        let sql = "SELECT region /* , fake comma FROM fake */, AGGREGATE(revenue) FROM sales";
        let info = parse_select(sql).unwrap();
        assert_eq!(info.items.len(), 2);
        let first = &info.items[0];
        assert_eq!(
            sql[first.start_pos as usize..first.end_pos as usize].trim(),
            "region /* , fake comma FROM fake */"
        );
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_parse_expression() {
        let info = parse_expression("SUM(amount)").unwrap();
        assert!(info.is_aggregate);
        assert_eq!(info.aggregate_func, Some("SUM".to_string()));
        assert_eq!(info.inner_expr, Some("amount".to_string()));
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_replace_range() {
        let result = replace_range("SELECT foo FROM bar", 7, 10, "baz").unwrap();
        assert_eq!(result, "SELECT baz FROM bar");
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_apply_replacements() {
        let replacements = vec![Replacement {
            start_pos: 7,
            end_pos: 10,
            replacement: "baz".to_string(),
        }];
        let result = apply_replacements("SELECT foo FROM bar", &replacements).unwrap();
        assert_eq!(result, "SELECT baz FROM bar");
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_qualify_expression() {
        let result = qualify_expression(
            "year between date '2023-01-01' and date '2025-01-01'",
            "_inner",
        )
        .unwrap();
        assert_eq!(
            result,
            "_inner.year BETWEEN DATE '2023-01-01' AND DATE '2025-01-01'"
        );
    }

    #[test]
    #[ignore = "requires C++ library to be linked"]
    fn test_expand_aggregate_call() {
        let result =
            expand_aggregate_call("revenue", "SUM", &[], "sales", None, None, &[]).unwrap();
        assert!(result.contains("SUM"));
        assert!(result.contains("revenue"));
        assert!(result.contains("sales"));
    }

    #[test]
    #[ignore = "requires C++ parser callbacks and SQLCTX_DUCKDB_BINARY"]
    fn expand_aggregate_call_executes_qualified_predicates() {
        let schema = expand_aggregate_call(
            "amount",
            "SUM",
            &[AtModifier::visible()],
            "analytics.sales",
            None,
            Some("sales.region = 'west' AND EXISTS (SELECT 1 FROM analytics.sales sales WHERE sales.region = 'east')"),
            &[],
        ).unwrap();
        let dotted = expand_aggregate_call(
            "amount",
            "SUM",
            &[AtModifier::where_clause("_inner.region = 'west'")],
            r#""analytics.sales""#,
            Some("_inner"),
            None,
            &[],
        )
        .unwrap();
        let grouped = expand_aggregate_call(
            "amount",
            "SUM",
            &[],
            "analytics.sales",
            None,
            None,
            &["region".into()],
        )
        .unwrap();
        let sql = format!(
            r#"create schema analytics;
            create table analytics.sales as select * from (values ('west', 20), ('east', 30)) t(region, amount);
            create table "analytics.sales" as select * from (values ('west', 50), ('east', 60)) t(region, amount);
            select {schema}, {dotted}, {grouped}
            from analytics.sales cross join "analytics.sales" _inner
            where sales.region = 'east' and _inner.region = 'east';"#
        );
        let output = std::process::Command::new(std::env::var_os("SQLCTX_DUCKDB_BINARY").unwrap())
            .args([
                "-no-init",
                "-csv",
                "-noheader",
                "-bail",
                ":memory:",
                "-c",
                &sql,
            ])
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(String::from_utf8(output.stdout).unwrap().trim(), "20,50,30");
    }
}
