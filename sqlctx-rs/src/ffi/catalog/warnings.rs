//! Preserve compiler warnings for hosts that execute rewritten queries.

use super::*;

#[repr(C)]
pub struct SqlctxDiagnosticsResult {
    pub sql: *mut c_char,
    pub warnings: *mut c_char,
    pub error: *mut c_char,
}

fn diagnostics_result(
    operation: impl FnOnce() -> CatalogResult<(String, Vec<String>)> + Send,
) -> SqlctxDiagnosticsResult {
    let result = guard(|| {
        let (sql, warnings) = crate::semantic_input::with_semantic_stack(|| Ok(operation()))
            .map_err(|error| error.to_string())??;
        let sql_c =
            CString::new(sql).map_err(|_| "generated SQL contains a NUL byte".to_owned())?;
        let warnings_c = CString::new(warnings.join("\n"))
            .map_err(|_| "compiler warnings contain a NUL byte".to_owned())?;
        Ok((sql_c, warnings_c))
    });
    match result {
        Ok((sql, warnings)) => SqlctxDiagnosticsResult {
            sql: sql.into_raw(),
            warnings: warnings.into_raw(),
            error: ptr::null_mut(),
        },
        Err(error) => SqlctxDiagnosticsResult {
            sql: ptr::null_mut(),
            warnings: ptr::null_mut(),
            error: semantic_error(error),
        },
    }
}

#[no_mangle]
pub extern "C" fn sqlctx_snapshot_rewrite_with_warnings(
    snapshot: *const c_char,
    sql: *const c_char,
) -> SqlctxDiagnosticsResult {
    snapshot_rewrite_with_warnings(snapshot, sql, false)
}

#[no_mangle]
pub extern "C" fn sqlctx_snapshot_rewrite_with_warnings_native(
    snapshot: *const c_char,
    sql: *const c_char,
) -> SqlctxDiagnosticsResult {
    snapshot_rewrite_with_warnings(snapshot, sql, true)
}

fn snapshot_rewrite_with_warnings(
    snapshot: *const c_char,
    sql: *const c_char,
    native_measure_helpers: bool,
) -> SqlctxDiagnosticsResult {
    // Copy FFI inputs inside catch_unwind before entering the protected worker stack.
    let inputs = guard(|| {
        Ok((
            optional_arg(snapshot, "snapshot")?,
            required_arg(sql, "sql")?,
        ))
    });
    diagnostics_result(|| {
        let (snapshot, sql) = inputs?;
        let graph = Snapshot::parse(&snapshot)?.into_graph()?;
        let views = views::PreparedViews::new(&graph)?;
        rewrite_prepared_graph_diagnostics(&graph, &views, &sql, native_measure_helpers)
    })
}

#[no_mangle]
pub extern "C" fn sqlctx_compiler_rewrite_with_warnings(
    compiler: *const compiler::SqlctxCompiler,
    sql: *const c_char,
) -> SqlctxDiagnosticsResult {
    let inputs = guard(|| {
        let compiler = unsafe { compiler.as_ref() }.ok_or("null compiler pointer")?;
        let sql = required_arg(sql, "sql")?;
        Ok((compiler, sql))
    });
    diagnostics_result(|| {
        let (compiler, sql) = inputs?;
        rewrite_prepared_graph_diagnostics(
            &compiler.graph,
            &compiler.views,
            &sql,
            compiler.native_measure_helpers,
        )
    })
}

#[no_mangle]
pub extern "C" fn sqlctx_free_diagnostics_result(result: SqlctxDiagnosticsResult) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        sqlctx_free(result.sql);
        sqlctx_free(result.warnings);
        sqlctx_free(result.error);
    }));
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Metric, Model};

    fn snapshot() -> CString {
        let mut model = Model::new("sales", "id")
            .with_table("raw_sales")
            .with_dimension(Dimension::categorical("year"))
            .with_dimension(Dimension::categorical("date"))
            .with_dimension(Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        CString::new(serde_json::to_string(&Snapshot::from_graph(&graph)).unwrap()).unwrap()
    }

    fn take(result: SqlctxDiagnosticsResult) -> (String, String) {
        let error = if result.error.is_null() {
            String::new()
        } else {
            unsafe { CStr::from_ptr(result.error) }
                .to_string_lossy()
                .into_owned()
        };
        assert!(error.is_empty(), "{error}");
        let sql = unsafe { CStr::from_ptr(result.sql) }
            .to_str()
            .unwrap()
            .to_string();
        let warnings = unsafe { CStr::from_ptr(result.warnings) }
            .to_str()
            .unwrap()
            .to_string();
        sqlctx_free_diagnostics_result(result);
        (sql, warnings)
    }

    #[test]
    fn warning_ffi_preserves_compiler_sql_and_only_warns_for_dropped_filters() {
        let snapshot = snapshot();
        let mut error = ptr::null_mut();
        let compiler = compiler::sqlctx_compiler_create(snapshot.as_ptr(), &mut error);
        assert!(error.is_null() && !compiler.is_null());
        for (modifier, filter, warns) in [
            ("SET year=year-1", "region='North'", true),
            ("VISIBLE SET year=year-1", "region='North'", false),
            ("SET year=year-1", "year=2024", false),
            ("ALL", "region='North'", true),
            ("ALL region", "date = DATE '2023-01-01'", true),
            ("ALL region", "\"date\" = DATE '2023-01-01'", true),
            ("ALL region", "sales.date = DATE '2023-01-01'", true),
            (
                "ALL region",
                "CAST(calendar.dt AS DATE) = DATE '2023-01-01'",
                false,
            ),
        ] {
            let query = CString::new(format!(
                "SELECT year, AGGREGATE(revenue) AT ({modifier}) FROM sales WHERE {filter}"
            ))
            .unwrap();
            let (sql, warnings) = take(sqlctx_snapshot_rewrite_with_warnings(
                snapshot.as_ptr(),
                query.as_ptr(),
            ));
            assert_eq!(
                warnings.contains("does not preserve outer WHERE"),
                warns,
                "{warnings}"
            );
            assert_eq!(
                take(sqlctx_compiler_rewrite_with_warnings(
                    compiler,
                    query.as_ptr()
                )),
                (sql, warnings)
            );
        }
        compiler::sqlctx_compiler_free(compiler);
    }
}
