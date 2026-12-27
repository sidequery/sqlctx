//! C FFI bindings for yardstick-rs
//!
//! Exposes the Measures in SQL functionality to C/C++ consumers like the DuckDB extension.
//!
//! Safety: These functions are `extern "C"` and expect valid C strings.
//! Callers must ensure pointers are valid. Documented in header.
#![allow(clippy::not_unsafe_ptr_arg_deref)]

use std::ffi::{CStr, CString};
use std::os::raw::{c_char, c_void};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;

fn catch_or<T>(default: T, f: impl FnOnce() -> T) -> T {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or(default)
}

fn catch_result<T>(on_panic: impl FnOnce(String) -> T, f: impl FnOnce() -> T) -> T {
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(value) => value,
        Err(payload) => {
            let detail = payload
                .downcast_ref::<&str>()
                .map(|s| (*s).to_owned())
                .or_else(|| payload.downcast_ref::<String>().cloned())
                .unwrap_or_else(|| "internal panic".to_owned());
            on_panic(format!("Error: yardstick compiler panicked: {detail}"))
        }
    }
}

use crate::duckdb_measures::sql::measures::{
    bypass_measure_view_overlay, pop_measure_view_overlay, push_measure_view_overlay,
    set_measure_view_overlay,
};
use crate::duckdb_measures::sql::{
    drop_measure_view, drop_measure_view_from_sql, expand_aggregate_with_at, expand_curly_braces,
    extract_drop_view_name, extract_view_name, get_measure_aggregation, get_measure_view,
    has_aggregate_function, has_as_measure, has_at_syntax, has_curly_brace_measure,
    has_implicit_measure_refs, has_measure_at_refs, process_create_view, restore_measure_view,
    MeasureView,
};

/// Result from processing CREATE VIEW with AS MEASURE
#[repr(C)]
pub struct YardstickCreateViewResult {
    /// Whether this had AS MEASURE columns
    pub is_measure_view: bool,
    /// View name (null if not a view)
    pub view_name: *mut c_char,
    /// Clean SQL with AS MEASURE removed (to execute)
    pub clean_sql: *mut c_char,
    /// Error message (null if success)
    pub error: *mut c_char,
}

/// Result from expanding AGGREGATE() calls
#[repr(C)]
pub struct YardstickAggregateResult {
    /// Whether any AGGREGATE() calls were expanded
    pub had_aggregate: bool,
    /// Expanded SQL
    pub expanded_sql: *mut c_char,
    /// Error message (null if success)
    pub error: *mut c_char,
    /// Warning message(s), separated by newlines (null if none)
    pub warnings: *mut c_char,
}

/// Normalize percentile expressions before registering a measure view.
/// The caller frees the returned string with yardstick_free.
#[no_mangle]
pub extern "C" fn yardstick_rewrite_percentile_within_group(sql: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if sql.is_null() {
            return ptr::null_mut();
        }
        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return ptr::null_mut(),
            }
        };
        to_c_string(
            &crate::duckdb_measures::sql::measures::rewrite_percentile_within_group(sql_str),
        )
    })
}

/// Check if SQL contains "AS MEASURE" pattern
#[no_mangle]
pub extern "C" fn yardstick_has_as_measure(sql: *const c_char) -> bool {
    catch_or(false, || {
        if sql.is_null() {
            return false;
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return false,
            }
        };

        has_as_measure(sql_str)
    })
}

/// Check if SQL contains AGGREGATE() or implicit measure references
#[no_mangle]
pub extern "C" fn yardstick_has_aggregate(sql: *const c_char) -> bool {
    catch_or(false, || {
        if sql.is_null() {
            return false;
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return false,
            }
        };

        has_aggregate_function(sql_str)
            || has_implicit_measure_refs(sql_str)
            || has_measure_at_refs(sql_str)
    })
}

/// Drop a measure view from the catalog if the SQL is a DROP VIEW statement
#[no_mangle]
pub extern "C" fn yardstick_drop_measure_view_from_sql(sql: *const c_char) -> bool {
    catch_or(false, || {
        if sql.is_null() {
            return false;
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return false,
            }
        };

        drop_measure_view_from_sql(sql_str)
    })
}

/// Extract the view name from a CREATE VIEW statement.
#[no_mangle]
pub extern "C" fn yardstick_extract_view_name(sql: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if sql.is_null() {
            return ptr::null_mut();
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return ptr::null_mut(),
            }
        };

        extract_view_name(sql_str)
            .map(|name| to_c_string(&name))
            .unwrap_or(ptr::null_mut())
    })
}

/// Extract the view name from a DROP VIEW statement.
#[no_mangle]
pub extern "C" fn yardstick_extract_drop_view_name(sql: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if sql.is_null() {
            return ptr::null_mut();
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return ptr::null_mut(),
            }
        };

        extract_drop_view_name(sql_str)
            .map(|name| to_c_string(&name))
            .unwrap_or(ptr::null_mut())
    })
}

/// Identify measure placeholders while deriving a pivot's implicit dimensions.
#[no_mangle]
pub extern "C" fn yardstick_is_measure_column(
    view_name: *const c_char,
    column_name: *const c_char,
) -> bool {
    catch_or(false, || {
        if view_name.is_null() || column_name.is_null() {
            return false;
        }
        let view_name = unsafe { CStr::from_ptr(view_name).to_str() };
        let column_name = unsafe { CStr::from_ptr(column_name).to_str() };
        let (Ok(view_name), Ok(column_name)) = (view_name, column_name) else {
            return false;
        };
        get_measure_view(view_name).is_some_and(|view| {
            view.measures
                .iter()
                .any(|measure| measure.column_name.eq_ignore_ascii_case(column_name))
        })
    })
}

/// The native lineage planner needs the defining projection as well as its row source.
#[no_mangle]
pub extern "C" fn yardstick_measure_query(key: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if key.is_null() {
            return ptr::null_mut();
        }
        let Ok(key) = (unsafe { CStr::from_ptr(key) }).to_str() else {
            return ptr::null_mut();
        };
        get_measure_view(key).map_or(ptr::null_mut(), |view| to_c_string(&view.base_query))
    })
}

/// # Safety
/// Both inputs must be readable NUL-terminated strings for the duration of the call.
/// Release a non-null result once with `yardstick_free`.
#[no_mangle]
pub unsafe extern "C" fn yardstick_current_intersection(
    left: *const c_char,
    right: *const c_char,
) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if left.is_null() || right.is_null() {
            return ptr::null_mut();
        }
        let (Ok(left), Ok(right)) = (
            CStr::from_ptr(left).to_str(),
            CStr::from_ptr(right).to_str(),
        ) else {
            return ptr::null_mut();
        };
        to_c_string(&crate::duckdb_measures::sql::measures::intersect_choices(
            left, right,
        ))
    })
}

/// # Safety
/// `domain` must be a readable NUL-terminated string for the duration of the call.
/// Release a non-null result once with `yardstick_free`.
#[no_mangle]
pub unsafe extern "C" fn yardstick_current_singleton(domain: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if domain.is_null() {
            return ptr::null_mut();
        }
        let Ok(domain) = CStr::from_ptr(domain).to_str() else {
            return ptr::null_mut();
        };
        to_c_string(&crate::duckdb_measures::sql::measures::singleton_choice(
            domain,
        ))
    })
}

#[no_mangle]
pub extern "C" fn yardstick_measure_formula(
    key: *const c_char,
    column: *const c_char,
) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if key.is_null() || column.is_null() {
            return ptr::null_mut();
        }
        let Ok(key) = (unsafe { CStr::from_ptr(key) }).to_str() else {
            return ptr::null_mut();
        };
        let Ok(column) = (unsafe { CStr::from_ptr(column) }).to_str() else {
            return ptr::null_mut();
        };
        get_measure_view(key)
            .and_then(|view| {
                view.measures
                    .into_iter()
                    .find(|m| m.column_name.eq_ignore_ascii_case(column))
            })
            .map_or(ptr::null_mut(), |measure| to_c_string(&measure.expression))
    })
}

#[no_mangle]
pub extern "C" fn yardstick_projected_fact_id(key: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if key.is_null() {
            return ptr::null_mut();
        }
        let Ok(key) = (unsafe { CStr::from_ptr(key) }).to_str() else {
            return ptr::null_mut();
        };
        get_measure_view(key)
            .and_then(|view| view.projected_fact_id)
            .map_or(ptr::null_mut(), |id| to_c_string(&id))
    })
}

/// Rename the columns of a direct legacy view without changing its input rows.
/// Move every slot from the original metadata so swaps are simultaneous.
/// Returns `true` if the aliased view was imported into an active namespace.
///
/// # Safety
/// `names` and `aliases` must each hold `count` readable pointers. Each entry,
/// `source` and `key` must point to a valid C string throughout the call.
#[no_mangle]
pub unsafe extern "C" fn yardstick_alias_measure_view(
    source: *const c_char,
    key: *const c_char,
    names: *const *const c_char,
    aliases: *const *const c_char,
    count: usize,
) -> bool {
    catch_or(false, || {
        if source.is_null()
            || key.is_null()
            || (count > 0 && (names.is_null() || aliases.is_null()))
        {
            return false;
        }
        let Ok(source) = CStr::from_ptr(source).to_str() else {
            return false;
        };
        let Ok(key) = CStr::from_ptr(key).to_str() else {
            return false;
        };
        let Some(mut view) = get_measure_view(source) else {
            return false;
        };
        let measures = std::mem::take(&mut view.measures);
        let dimensions = std::mem::take(&mut view.dimension_exprs);
        for i in 0..count {
            let name_ptr = *names.add(i);
            let alias_ptr = *aliases.add(i);
            if name_ptr.is_null() || alias_ptr.is_null() {
                return false;
            }
            let Ok(name) = CStr::from_ptr(name_ptr).to_str() else {
                return false;
            };
            let Ok(alias) = CStr::from_ptr(alias_ptr).to_str() else {
                return false;
            };
            if let Some(measure) = measures
                .iter()
                .find(|m| m.column_name.eq_ignore_ascii_case(name))
            {
                let mut measure = measure.clone();
                measure.column_name = alias.to_owned();
                view.measures.push(measure);
            } else {
                let expression = dimensions
                    .get(&name.to_ascii_lowercase())
                    .cloned()
                    .unwrap_or_else(|| format!("\"{}\"", name.replace('"', "\"\"")));
                view.dimension_exprs
                    .insert(alias.to_ascii_lowercase(), expression);
            }
        }
        crate::duckdb_measures::sql::measures::import_measure_view(key, view)
    })
}

/// Import only the measures exposed by this projection. Its rows have already
/// been restricted to original identities retained by all intervening queries.
/// Returns `true` if the projected view was imported into an active namespace.
///
/// # Safety
/// `names`, `expressions` and `formulas` must each hold `count` readable pointers.
/// All string arguments and array entries must point to valid C strings for
/// the duration of the call, except that individual formulas may be null.
#[no_mangle]
pub unsafe extern "C" fn yardstick_project_measure_view(
    source: *const c_char,
    key: *const c_char,
    rows: *const c_char,
    projection: *const c_char,
    names: *const *const c_char,
    expressions: *const *const c_char,
    formulas: *const *const c_char,
    count: usize,
    fact_id: *const c_char,
    volatile_projection: bool,
) -> bool {
    catch_or(false, || {
        if source.is_null()
            || key.is_null()
            || rows.is_null()
            || projection.is_null()
            || (count > 0 && (names.is_null() || expressions.is_null() || formulas.is_null()))
        {
            return false;
        }
        let (Ok(source), Ok(key), Ok(rows), Ok(projection)) = (
            CStr::from_ptr(source).to_str(),
            CStr::from_ptr(key).to_str(),
            CStr::from_ptr(rows).to_str(),
            CStr::from_ptr(projection).to_str(),
        ) else {
            return false;
        };
        let fact_id = if fact_id.is_null() {
            None
        } else {
            let Ok(id) = CStr::from_ptr(fact_id).to_str() else {
                return false;
            };
            (!id.is_empty()).then(|| id.to_owned())
        };
        let Some(mut view) = get_measure_view(source) else {
            return false;
        };
        let original = std::mem::take(&mut view.measures);
        view.dimension_exprs.clear();
        view.group_by_cols.clear();
        for i in 0..count {
            let name_ptr = *names.add(i);
            let expr_ptr = *expressions.add(i);
            if name_ptr.is_null() || expr_ptr.is_null() {
                return false;
            }
            let Ok(name) = CStr::from_ptr(name_ptr).to_str() else {
                return false;
            };
            let Ok(expr) = CStr::from_ptr(expr_ptr).to_str() else {
                return false;
            };
            if let Some(measure) = original
                .iter()
                .find(|m| m.column_name.eq_ignore_ascii_case(expr))
            {
                let mut measure = measure.clone();
                measure.column_name = name.to_owned();
                let formula_ptr = *formulas.add(i);
                if !formula_ptr.is_null() {
                    let Ok(formula) = CStr::from_ptr(formula_ptr).to_str() else {
                        return false;
                    };
                    measure.expression = formula.to_owned();
                }
                view.measures.push(measure);
            } else {
                view.dimension_exprs
                    .insert(name.to_ascii_lowercase(), expr.to_owned());
            }
        }
        view.base_query = projection.to_owned();
        view.metadata_query_sql = None;
        view.base_relation_sql = Some(rows.to_owned());
        view.projected_fact_id = fact_id;
        view.volatile_projection = volatile_projection;
        view.retained_fact_id = None;
        view.base_table = None;
        crate::duckdb_measures::sql::measures::import_measure_view(key, view)
    })
}

/// Snapshot a measure view catalog entry before a speculative rewrite mutates it.
#[no_mangle]
pub extern "C" fn yardstick_snapshot_measure_view(view_name: *const c_char) -> *mut c_void {
    catch_or(ptr::null_mut(), || {
        if view_name.is_null() {
            return ptr::null_mut();
        }

        let view_name_str = unsafe {
            match CStr::from_ptr(view_name).to_str() {
                Ok(s) => s,
                Err(_) => return ptr::null_mut(),
            }
        };

        let snapshot: Option<MeasureView> = get_measure_view(view_name_str);
        Box::into_raw(Box::new(snapshot)) as *mut c_void
    })
}

#[no_mangle]
pub extern "C" fn yardstick_push_measure_view_overlay() {
    catch_or((), push_measure_view_overlay);
}

#[no_mangle]
pub extern "C" fn yardstick_pop_measure_view_overlay() {
    catch_or((), pop_measure_view_overlay);
}

#[no_mangle]
pub extern "C" fn yardstick_push_measure_view_namespace() {
    catch_or((), || {
        crate::duckdb_measures::sql::measures::push_measure_view_namespace();
    });
}

#[no_mangle]
pub extern "C" fn yardstick_pop_measure_view_namespace() {
    catch_or((), || {
        crate::duckdb_measures::sql::measures::pop_measure_view_namespace();
    });
}

/// Copy the native view version's immutable metadata into this binding.
/// Returns `true` if a view was imported into an active namespace.
#[no_mangle]
pub extern "C" fn yardstick_import_measure_view(
    key: *const c_char,
    snapshot: *const c_void,
) -> bool {
    catch_or(false, || {
        if key.is_null() || snapshot.is_null() {
            return false;
        }
        let Ok(key) = (unsafe { CStr::from_ptr(key) }).to_str() else {
            return false;
        };
        if let Some(view) = unsafe { &*snapshot.cast::<Option<MeasureView>>() } {
            crate::duckdb_measures::sql::measures::import_measure_view(key, view.clone())
        } else {
            false
        }
    })
}

#[no_mangle]
pub extern "C" fn yardstick_rename_measure_view(old_name: *const c_char, new_name: *const c_char) {
    catch_or((), || {
        if old_name.is_null() || new_name.is_null() {
            return;
        }
        let (Ok(old_name), Ok(new_name)) = (
            unsafe { CStr::from_ptr(old_name) }.to_str(),
            unsafe { CStr::from_ptr(new_name) }.to_str(),
        ) else {
            return;
        };
        crate::duckdb_measures::sql::measures::rename_measure_view(old_name, new_name);
    });
}

#[no_mangle]
pub extern "C" fn yardstick_set_measure_view_overlay(name: *const c_char, snapshot: *const c_void) {
    catch_or((), || {
        if name.is_null() {
            return;
        }
        let Ok(name) = (unsafe { CStr::from_ptr(name) }).to_str() else {
            return;
        };
        let view = if snapshot.is_null() {
            None
        } else {
            unsafe { &*(snapshot as *const Option<MeasureView>) }.clone()
        };
        set_measure_view_overlay(name, view);
    });
}

#[no_mangle]
pub extern "C" fn yardstick_bypass_measure_view_overlay(name: *const c_char) {
    catch_or((), || {
        if name.is_null() {
            return;
        }
        if let Ok(name) = (unsafe { CStr::from_ptr(name) }).to_str() {
            bypass_measure_view_overlay(name);
        }
    });
}

/// Create a snapshot representing an absent catalog entry.
#[no_mangle]
pub extern "C" fn yardstick_empty_measure_view_snapshot() -> *mut c_void {
    catch_or(ptr::null_mut(), || {
        let snapshot: Option<MeasureView> = None;
        Box::into_raw(Box::new(snapshot)) as *mut c_void
    })
}

/// Restore a previously snapped catalog entry under `view_name`, or drop the view if it did not exist.
/// Always takes ownership of and frees `snapshot` (even if `view_name` is NULL or invalid UTF-8).
#[no_mangle]
pub extern "C" fn yardstick_restore_measure_view_snapshot(
    view_name: *const c_char,
    snapshot: *mut c_void,
) {
    catch_or((), || {
        if snapshot.is_null() {
            return;
        }

        let snapshot = unsafe { Box::from_raw(snapshot as *mut Option<MeasureView>) };
        if view_name.is_null() {
            return;
        }

        let view_name_str = unsafe {
            match CStr::from_ptr(view_name).to_str() {
                Ok(s) => s,
                Err(_) => return,
            }
        };

        match *snapshot {
            Some(mut view) => {
                view.view_name = view_name_str.to_owned();
                restore_measure_view(view);
            }
            None => {
                drop_measure_view(view_name_str);
            }
        }
    });
}

/// Free a measure view snapshot without restoring it.
#[no_mangle]
pub extern "C" fn yardstick_free_measure_view_snapshot(snapshot: *mut c_void) {
    catch_or((), || {
        if snapshot.is_null() {
            return;
        }
        unsafe {
            drop(Box::from_raw(snapshot as *mut Option<MeasureView>));
        }
    });
}

/// Check if SQL contains curly brace measure syntax: `{column}`
#[no_mangle]
pub extern "C" fn yardstick_has_curly_brace(sql: *const c_char) -> bool {
    catch_or(false, || {
        if sql.is_null() {
            return false;
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return false,
            }
        };

        has_curly_brace_measure(sql_str)
    })
}

/// Expand curly brace syntax `{column}` to `AGGREGATE(column)`
#[no_mangle]
pub extern "C" fn yardstick_expand_curly_braces(sql: *const c_char) -> *mut c_char {
    catch_or(ptr::null_mut(), || {
        if sql.is_null() {
            return ptr::null_mut();
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return ptr::null_mut(),
            }
        };

        let expanded = expand_curly_braces(sql_str);
        to_c_string(&expanded)
    })
}

/// Process CREATE VIEW statement, extracting AS MEASURE definitions
#[no_mangle]
pub extern "C" fn yardstick_process_create_view(sql: *const c_char) -> YardstickCreateViewResult {
    catch_result(
        |error| YardstickCreateViewResult {
            is_measure_view: false,
            view_name: ptr::null_mut(),
            clean_sql: ptr::null_mut(),
            error: to_error_c_string(&error),
        },
        || {
            if sql.is_null() {
                return YardstickCreateViewResult {
                    is_measure_view: false,
                    view_name: ptr::null_mut(),
                    clean_sql: ptr::null_mut(),
                    error: to_error_c_string("Error: null sql pointer"),
                };
            }

            let sql_str = unsafe {
                match CStr::from_ptr(sql).to_str() {
                    Ok(s) => s,
                    Err(e) => {
                        return YardstickCreateViewResult {
                            is_measure_view: false,
                            view_name: ptr::null_mut(),
                            clean_sql: ptr::null_mut(),
                            error: to_error_c_string(&format!("Error: invalid UTF-8: {e}")),
                        };
                    }
                }
            };

            let result = process_create_view(sql_str);

            let clean_sql = to_c_string(&result.clean_sql);
            let mut view_name_nul_err = false;
            let view_name = match result.view_name {
                Some(ref name) => {
                    let ptr = to_c_string(name);
                    if ptr.is_null() {
                        view_name_nul_err = true;
                    }
                    ptr
                }
                None => ptr::null_mut(),
            };
            let error = if let Some(err) = result.error {
                to_error_c_string(&err)
            } else if clean_sql.is_null() {
                to_error_c_string("Error: rewritten view SQL contains an interior NUL byte")
            } else if view_name_nul_err {
                to_error_c_string("Error: view name contains an interior NUL byte")
            } else {
                ptr::null_mut()
            };

            YardstickCreateViewResult {
                is_measure_view: result.is_measure_view,
                view_name,
                clean_sql,
                error,
            }
        },
    )
}

/// Expand AGGREGATE() function calls in a SELECT statement
#[no_mangle]
pub extern "C" fn yardstick_expand_aggregate(sql: *const c_char) -> YardstickAggregateResult {
    expand_sql(sql, expand_aggregate_with_at)
}

/// Expand a declaration's retained projection exactly like its physical SELECT.
#[no_mangle]
pub extern "C" fn yardstick_expand_inherited_projection(
    sql: *const c_char,
) -> YardstickAggregateResult {
    expand_sql(
        sql,
        crate::duckdb_measures::sql::measures::expand_inherited_projection,
    )
}

fn expand_sql(
    sql: *const c_char,
    expand: fn(&str) -> crate::duckdb_measures::sql::AggregateExpandResult,
) -> YardstickAggregateResult {
    catch_result(
        |error| YardstickAggregateResult {
            had_aggregate: false,
            expanded_sql: ptr::null_mut(),
            error: to_error_c_string(&error),
            warnings: ptr::null_mut(),
        },
        || {
            if sql.is_null() {
                return YardstickAggregateResult {
                    had_aggregate: false,
                    expanded_sql: ptr::null_mut(),
                    error: to_error_c_string("Error: null sql pointer"),
                    warnings: ptr::null_mut(),
                };
            }

            let sql_str = unsafe {
                match CStr::from_ptr(sql).to_str() {
                    Ok(s) => s,
                    Err(e) => {
                        return YardstickAggregateResult {
                            had_aggregate: false,
                            expanded_sql: ptr::null_mut(),
                            error: to_error_c_string(&format!("Error: invalid UTF-8: {e}")),
                            warnings: ptr::null_mut(),
                        };
                    }
                }
            };

            let result = expand(sql_str);

            let expanded_sql = to_c_string(&result.expanded_sql);
            let error = if let Some(err) = result.error {
                to_error_c_string(&err)
            } else if expanded_sql.is_null() {
                to_error_c_string("Error: expanded SQL contains an interior NUL byte")
            } else {
                ptr::null_mut()
            };

            YardstickAggregateResult {
                had_aggregate: result.had_aggregate,
                expanded_sql,
                error,
                warnings: if result.warnings.is_empty() {
                    ptr::null_mut()
                } else {
                    to_error_c_string(&result.warnings.join("\n"))
                },
            }
        },
    )
}

/// Check if SQL contains AT syntax (AGGREGATE() AT ())
#[no_mangle]
pub extern "C" fn yardstick_has_at_syntax(sql: *const c_char) -> bool {
    catch_or(false, || {
        if sql.is_null() {
            return false;
        }

        let sql_str = unsafe {
            match CStr::from_ptr(sql).to_str() {
                Ok(s) => s,
                Err(_) => return false,
            }
        };

        has_at_syntax(sql_str)
    })
}

/// Result from looking up measure aggregation
#[repr(C)]
pub struct YardstickMeasureAggResult {
    /// Aggregation function name (lowercase: "sum", "count", etc.) or null if not found
    pub aggregation: *mut c_char,
    /// View name where the measure was found, or null if not found
    pub view_name: *mut c_char,
}

/// Look up the aggregation function for a measure column
#[no_mangle]
pub extern "C" fn yardstick_get_measure_aggregation(
    column_name: *const c_char,
) -> YardstickMeasureAggResult {
    catch_or(
        YardstickMeasureAggResult {
            aggregation: ptr::null_mut(),
            view_name: ptr::null_mut(),
        },
        || {
            if column_name.is_null() {
                return YardstickMeasureAggResult {
                    aggregation: ptr::null_mut(),
                    view_name: ptr::null_mut(),
                };
            }

            let name_str = unsafe {
                match CStr::from_ptr(column_name).to_str() {
                    Ok(s) => s,
                    Err(_) => {
                        return YardstickMeasureAggResult {
                            aggregation: ptr::null_mut(),
                            view_name: ptr::null_mut(),
                        };
                    }
                }
            };

            match get_measure_aggregation(name_str) {
                Some((agg_fn, view_name)) => YardstickMeasureAggResult {
                    aggregation: to_c_string(&agg_fn),
                    view_name: to_c_string(&view_name),
                },
                None => YardstickMeasureAggResult {
                    aggregation: ptr::null_mut(),
                    view_name: ptr::null_mut(),
                },
            }
        },
    )
}

/// Free a string returned by yardstick functions
#[no_mangle]
pub extern "C" fn yardstick_free(ptr: *mut c_char) {
    catch_or((), || {
        if !ptr.is_null() {
            unsafe {
                drop(CString::from_raw(ptr));
            }
        }
    });
}

/// Free a YardstickMeasureAggResult
#[no_mangle]
pub extern "C" fn yardstick_free_measure_agg_result(result: YardstickMeasureAggResult) {
    yardstick_free(result.aggregation);
    yardstick_free(result.view_name);
}

/// Free a YardstickCreateViewResult
#[no_mangle]
pub extern "C" fn yardstick_free_create_view_result(result: YardstickCreateViewResult) {
    yardstick_free(result.view_name);
    yardstick_free(result.clean_sql);
    yardstick_free(result.error);
}

/// Free a YardstickAggregateResult
#[no_mangle]
pub extern "C" fn yardstick_free_aggregate_result(result: YardstickAggregateResult) {
    yardstick_free(result.expanded_sql);
    yardstick_free(result.error);
    yardstick_free(result.warnings);
}

// Helper: convert Rust string to C string (returns NULL on interior NUL).
fn to_c_string(s: &str) -> *mut c_char {
    match CString::new(s) {
        Ok(cs) => cs.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

// Helper: convert error/diagnostic string to non-NULL C string, sanitizing interior NUL bytes
// so errors and panics never collapse to NULL (which callers treat as success).
fn to_error_c_string(s: &str) -> *mut c_char {
    if let Ok(cs) = CString::new(s) {
        return cs.into_raw();
    }
    let sanitized = s.replace('\0', "\\0");
    CString::new(sanitized)
        .unwrap_or_else(|_| CString::new("Error: internal diagnostic error").unwrap())
        .into_raw()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ffi_entry_points_handle_null_pointers_safely() {
        assert!(yardstick_measure_query(ptr::null()).is_null());
        assert!(yardstick_measure_formula(ptr::null(), ptr::null()).is_null());
        assert!(yardstick_projected_fact_id(ptr::null()).is_null());
        unsafe {
            assert!(yardstick_current_intersection(ptr::null(), ptr::null()).is_null());
            assert!(yardstick_current_singleton(ptr::null()).is_null());
            yardstick_alias_measure_view(ptr::null(), ptr::null(), ptr::null(), ptr::null(), 1);
            yardstick_project_measure_view(
                ptr::null(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                1,
                ptr::null(),
                false,
            );
        }
    }

    #[test]
    fn ffi_panic_guards_return_defaults_and_errors_without_unwinding() {
        assert!(!catch_or(false, || panic!("boom")));
        let msg = catch_result(|err| err, || panic!("unexpected state"));
        assert!(msg.contains("yardstick compiler panicked"), "{msg}");
        assert!(msg.contains("unexpected state"), "{msg}");
    }

    #[test]
    fn restore_snapshot_reclaims_box_when_view_name_is_invalid() {
        let snap1 = yardstick_empty_measure_view_snapshot();
        assert!(!snap1.is_null());
        yardstick_restore_measure_view_snapshot(ptr::null(), snap1);

        let snap2 = yardstick_empty_measure_view_snapshot();
        assert!(!snap2.is_null());
        let bad_utf8: [u8; 2] = [0xff, 0x00];
        yardstick_restore_measure_view_snapshot(bad_utf8.as_ptr() as *const c_char, snap2);
    }

    #[test]
    fn import_measure_view_replaces_case_insensitively() {
        use crate::duckdb_measures::sql::measures::{
            import_measure_view, pop_measure_view_namespace, push_measure_view_namespace,
        };
        push_measure_view_namespace();
        let make_view = |name: &str, expr: &str| MeasureView {
            view_name: name.to_owned(),
            base_query: format!("SELECT SUM({expr}) AS revenue FROM facts"),
            metadata_query_sql: None,
            base_table: Some("facts".to_owned()),
            base_relation_sql: None,
            projected_fact_id: None,
            retained_fact_id: None,
            volatile_projection: false,
            dimension_exprs: std::collections::HashMap::new(),
            group_by_cols: vec![],
            measures: vec![crate::duckdb_measures::sql::ViewMeasure {
                column_name: "revenue".to_owned(),
                expression: format!("SUM({expr})"),
                is_decomposable: true,
            }],
        };
        import_measure_view("Sales", make_view("Sales", "a"));
        import_measure_view("sales", make_view("sales", "b"));
        let view = get_measure_view("SALES").expect("case-insensitive lookup");
        assert_eq!(view.measures[0].expression, "SUM(b)");
        pop_measure_view_namespace();
    }

    #[test]
    fn to_error_c_string_sanitizes_interior_nul_bytes() {
        let ptr = to_error_c_string("bad\0error\0message");
        assert!(!ptr.is_null(), "error string must never collapse to NULL");
        let text = unsafe { CStr::from_ptr(ptr) }.to_str().unwrap().to_owned();
        yardstick_free(ptr);
        assert_eq!(text, "bad\\0error\\0message");
    }

    #[test]
    fn import_and_alias_return_false_without_active_namespace() {
        let snap = yardstick_empty_measure_view_snapshot();
        let key = CString::new("isolated_v").unwrap();
        assert!(!yardstick_import_measure_view(key.as_ptr(), snap));
        yardstick_free_measure_view_snapshot(snap);

        let src = CString::new("missing_src").unwrap();
        assert!(!unsafe {
            yardstick_alias_measure_view(src.as_ptr(), key.as_ptr(), ptr::null(), ptr::null(), 0)
        });
    }

    #[test]
    fn rename_in_overlay_does_not_leak_to_permanent_catalog() {
        use crate::duckdb_measures::sql::measures::{
            pop_measure_view_overlay, push_measure_view_overlay, set_measure_view_overlay,
        };
        let old_c = CString::new("overlay_only_old_v").unwrap();
        let new_c = CString::new("overlay_only_new_v").unwrap();

        push_measure_view_overlay();
        set_measure_view_overlay(
            "overlay_only_old_v",
            Some(MeasureView {
                view_name: "overlay_only_old_v".to_owned(),
                base_query: "SELECT SUM(x) AS rev FROM facts".to_owned(),
                metadata_query_sql: None,
                base_table: Some("facts".to_owned()),
                base_relation_sql: None,
                projected_fact_id: None,
                retained_fact_id: None,
                volatile_projection: false,
                dimension_exprs: std::collections::HashMap::new(),
                group_by_cols: vec![],
                measures: vec![crate::duckdb_measures::sql::ViewMeasure {
                    column_name: "rev".to_owned(),
                    expression: "SUM(x)".to_owned(),
                    is_decomposable: true,
                }],
            }),
        );
        yardstick_rename_measure_view(old_c.as_ptr(), new_c.as_ptr());
        assert!(get_measure_view("overlay_only_old_v").is_none());
        assert!(get_measure_view("overlay_only_new_v").is_some());
        pop_measure_view_overlay();

        assert!(get_measure_view("overlay_only_old_v").is_none());
        assert!(get_measure_view("overlay_only_new_v").is_none());
    }
}
