//! Host-owned immutable graph handles. Never cache physical source bindings.

use super::*;

pub struct SqlctxCompiler {
    pub(super) graph: SemanticGraph,
    pub(super) views: views::PreparedViews,
    pub(super) native_measure_helpers: bool,
}

impl SqlctxCompiler {
    fn new(snapshot: &str, native_measure_helpers: bool) -> CatalogResult<Self> {
        let graph = Snapshot::parse(snapshot)?.into_graph()?;
        let views = views::PreparedViews::new(&graph)?;
        Ok(Self {
            graph,
            views,
            native_measure_helpers,
        })
    }
}

#[no_mangle]
pub extern "C" fn sqlctx_compiler_create(
    snapshot: *const c_char,
    error: *mut *mut c_char,
) -> *mut SqlctxCompiler {
    compiler_create(snapshot, error, false)
}

/// Create a compiler for a host that lowers internal native measure payloads.
#[no_mangle]
pub extern "C" fn sqlctx_compiler_create_native(
    snapshot: *const c_char,
    error: *mut *mut c_char,
) -> *mut SqlctxCompiler {
    compiler_create(snapshot, error, true)
}

fn compiler_create(
    snapshot: *const c_char,
    error: *mut *mut c_char,
    native_measure_helpers: bool,
) -> *mut SqlctxCompiler {
    if error.is_null() {
        return ptr::null_mut();
    }
    unsafe { *error = ptr::null_mut() };
    let result = guard(|| {
        let source = optional_arg(snapshot, "snapshot")?;
        crate::semantic_input::with_semantic_stack(|| {
            Ok(SqlctxCompiler::new(&source, native_measure_helpers))
        })
        .map_err(|error| error.to_string())?
    });
    match result {
        Ok(compiler) => Box::into_raw(Box::new(compiler)),
        Err(message) => {
            unsafe { *error = semantic_error(message) };
            ptr::null_mut()
        }
    }
}

#[no_mangle]
pub extern "C" fn sqlctx_compiler_rewrite(
    compiler: *const SqlctxCompiler,
    sql: *const c_char,
) -> SqlctxRewriteResult {
    semantic_result(
        guard(|| {
            let compiler = unsafe { compiler.as_ref() }.ok_or("null compiler pointer")?;
            let sql = required_arg(sql, "sql")?;
            rewrite_prepared_graph_diagnostics(
                &compiler.graph,
                &compiler.views,
                &sql,
                compiler.native_measure_helpers,
            )
            .map(|(sql, _)| sql)
        })
        .map_err(semantic_error),
    )
}

#[no_mangle]
pub extern "C" fn sqlctx_compiler_free(compiler: *mut SqlctxCompiler) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !compiler.is_null() {
            drop(unsafe { Box::from_raw(compiler) });
        }
    }));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compiler_is_snapshot_owned_and_matches_stateless_rewrite() {
        let (source, _) = apply(
            "",
            "",
            "model",
            "MODEL orders FROM raw_orders (sum(amount) AS revenue)",
            false,
        )
        .unwrap();
        let snapshot = CString::new(source.clone()).unwrap();
        let mut error = ptr::null_mut();
        let compiler = sqlctx_compiler_create(snapshot.as_ptr(), &mut error);
        assert!(!compiler.is_null());
        assert!(error.is_null());
        let handle = unsafe { &*compiler };
        assert!(std::ptr::eq(
            &handle.graph,
            handle.views.graph(&handle.graph)
        ));
        drop(snapshot);
        let query = CString::new("SELECT orders.revenue FROM orders").unwrap();
        let expected = rewrite_graph(
            &Snapshot::parse(&source).unwrap().into_graph().unwrap(),
            query.to_str().unwrap(),
        )
        .unwrap();
        for _ in 0..3 {
            let result = sqlctx_compiler_rewrite(compiler, query.as_ptr());
            assert!(result.error.is_null());
            assert_eq!(
                unsafe { CStr::from_ptr(result.sql) }.to_str().unwrap(),
                expected
            );
            super::super::super::sqlctx_free_result(result);
        }
        sqlctx_compiler_free(compiler);
    }

    #[test]
    fn named_view_handle_matches_stateless_rewrite_and_explain_at_each_grain() {
        fn result_text(result: SqlctxRewriteResult) -> String {
            assert!(
                result.error.is_null(),
                "{}",
                if result.error.is_null() {
                    String::new()
                } else {
                    unsafe { CStr::from_ptr(result.error) }
                        .to_string_lossy()
                        .into_owned()
                }
            );
            let text = unsafe { CStr::from_ptr(result.sql) }
                .to_str()
                .unwrap()
                .to_owned();
            super::super::super::sqlctx_free_result(result);
            text
        }
        let (source, _) = apply(
            "",
            "",
            "yaml",
            r#"
models:
  - name: orders
    table: raw_orders
    primary_key: id
    dimensions:
      - {name: status, type: categorical}
    metrics:
      - {name: paid, agg: sum, sql: amount, filters: ["status = 'paid'"]}
      - {name: rows, agg: count}
      - {name: average, type: ratio, numerator: paid, denominator: rows}
"#,
            false,
        )
        .unwrap();
        let (source, _) = apply(
            &source,
            "orders",
            "view",
            "sales AS SELECT status AS state, paid, average AS aov FROM orders",
            false,
        )
        .unwrap();
        let (source, _) = apply(
            &source,
            "orders",
            "view",
            "report AS SELECT state, paid AS total, aov FROM sales",
            false,
        )
        .unwrap();
        let snapshot = CString::new(source.clone()).unwrap();
        let mut error = ptr::null_mut();
        let compiler = sqlctx_compiler_create(snapshot.as_ptr(), &mut error);
        assert!(!compiler.is_null());
        assert!(error.is_null());
        drop(snapshot);
        let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
        for sql in [
            "SELECT total, aov FROM report",
            "SELECT state, total, aov FROM report",
            "SELECT aov FROM sales WHERE state = 'paid'",
            "SELECT total, aov FROM report",
        ] {
            let query = CString::new(sql).unwrap();
            let expected = rewrite_graph(&graph, sql).unwrap();
            assert_eq!(
                result_text(sqlctx_compiler_rewrite(compiler, query.as_ptr())),
                expected
            );
            let report: serde_json::Value = serde_json::from_str(&result_text(
                explain::sqlctx_compiler_explain(compiler, query.as_ptr()),
            ))
            .unwrap();
            let expected_report: serde_json::Value =
                serde_json::from_str(&explain::explain_graph(&graph, sql).unwrap()).unwrap();
            assert_eq!(report, expected_report);
            assert_eq!(report["sql"], expected);
        }
        let (replacement, _) = apply(
            &source,
            "orders",
            "item",
            "METRIC paid AS SUM(replacement_amount)",
            true,
        )
        .unwrap();
        let query = CString::new("SELECT total FROM report").unwrap();
        let original_sql = result_text(sqlctx_compiler_rewrite(compiler, query.as_ptr()));
        assert!(!original_sql.contains("replacement_amount"));
        let updated_graph = Snapshot::parse(&replacement).unwrap().into_graph().unwrap();
        assert!(rewrite_graph(&updated_graph, query.to_str().unwrap())
            .unwrap()
            .contains("replacement_amount"));
        sqlctx_compiler_free(compiler);
    }

    #[test]
    fn measure_rewrites_fit_small_host_worker_stacks() {
        let definition = serde_json::json!({
            "name": "sales",
            "source_sql": "SELECT region, amount FROM orders",
            "dimensions": [{"name": "region", "sql": "region"}],
            "measures": [{"name": "revenue", "sql": "SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END)"}]
        });
        let (snapshot, _) = apply("", "", "measure_view", &definition.to_string(), false).unwrap();
        std::thread::Builder::new()
            .stack_size(512 * 1024)
            .spawn(move || {
                let snapshot = CString::new(snapshot).unwrap();
                let query =
                    CString::new("SELECT region, AGGREGATE(revenue) FROM sales GROUP BY region")
                        .unwrap();
                let mut error = ptr::null_mut();
                let compiler = sqlctx_compiler_create(snapshot.as_ptr(), &mut error);
                assert!(error.is_null());
                assert!(!compiler.is_null());
                for result in [
                    sqlctx_snapshot_rewrite(snapshot.as_ptr(), query.as_ptr()),
                    sqlctx_compiler_rewrite(compiler, query.as_ptr()),
                ] {
                    assert!(result.error.is_null());
                    let sql = unsafe { CStr::from_ptr(result.sql) }.to_str().unwrap();
                    assert!(
                        sql.contains("SUM(CASE") && sql.contains("GROUP BY"),
                        "{sql}"
                    );
                    super::super::super::sqlctx_free_result(result);
                }
                let report = super::explain::sqlctx_snapshot_plan_explanation(
                    snapshot.as_ptr(),
                    query.as_ptr(),
                );
                assert!(report.error.is_null());
                assert!(!report.sql.is_null() && !report.report.is_null());
                super::explain::sqlctx_free_plan_explanation(report);
                sqlctx_compiler_free(compiler);
            })
            .unwrap()
            .join()
            .unwrap();
    }

    #[test]
    fn native_measure_payloads_require_explicit_host_capability() {
        fn take(result: SqlctxRewriteResult) -> Result<String, String> {
            let value = if result.error.is_null() {
                Ok(unsafe { CStr::from_ptr(result.sql) }
                    .to_string_lossy()
                    .into_owned())
            } else {
                assert!(result.sql.is_null());
                Err(unsafe { CStr::from_ptr(result.error) }
                    .to_string_lossy()
                    .into_owned())
            };
            super::super::super::sqlctx_free_result(result);
            value
        }
        let definition = serde_json::json!({
            "name": "sales",
            "source_sql": "SELECT region, amount FROM orders",
            "dimensions": [{"name": "region", "sql": "region"}],
            "measures": [{"name": "revenue", "sql": "SUM(amount)"}],
            "window_source_sql": "SELECT region, amount FROM orders",
            "window_dimensions": [{"name": "region", "sql": "region"}],
            "window_measures": [{"name": "revenue", "sql": "SUM(amount)"}]
        });
        let (snapshot, _) = apply("", "", "measure_view", &definition.to_string(), false).unwrap();
        let graph = Snapshot::parse(&snapshot).unwrap().into_graph().unwrap();
        let snapshot = CString::new(snapshot).unwrap();
        let mut error = ptr::null_mut();
        let ordinary = sqlctx_compiler_create(snapshot.as_ptr(), &mut error);
        assert!(!ordinary.is_null() && error.is_null());
        let native = sqlctx_compiler_create_native(snapshot.as_ptr(), &mut error);
        assert!(!native.is_null() && error.is_null());
        for (query, marker) in [
            ("SELECT AGGREGATE(revenue) FILTER (WHERE region='west') FROM sales", "__SQLCTX_DECORATED_MEASURE"),
            ("SELECT AGGREGATE(revenue) OVER (PARTITION BY region) FROM sales", "__SQLCTX_MEASURE_WINDOWS"),
            ("SELECT AGGREGATE(revenue) FROM sales s JOIN (VALUES ('west')) allowed(region) ON s.region=allowed.region", "__SQLCTX_VISIBLE_JOIN"),
        ] {
            let query = CString::new(query).unwrap();
            let rust_error = QueryRewriter::new(&graph).rewrite(query.to_str().unwrap()).unwrap_err();
            assert!(rust_error.to_string().contains("native measure helpers enabled"), "{rust_error}");
            for result in [
                sqlctx_snapshot_rewrite(snapshot.as_ptr(), query.as_ptr()),
                sqlctx_compiler_rewrite(ordinary, query.as_ptr()),
                explain::sqlctx_compiler_explain(ordinary, query.as_ptr()),
            ] {
                let error = take(result).unwrap_err();
                assert!(error.contains("native measure helpers enabled"), "{error}");
            }
            for result in [
                sqlctx_snapshot_rewrite_native(snapshot.as_ptr(), query.as_ptr()),
                sqlctx_compiler_rewrite(native, query.as_ptr()),
                explain::sqlctx_compiler_explain(native, query.as_ptr()),
            ] {
                let sql = take(result).unwrap();
                assert!(sql.contains(marker), "{sql}");
            }
            for result in [
                warnings::sqlctx_snapshot_rewrite_with_warnings(snapshot.as_ptr(), query.as_ptr()),
                warnings::sqlctx_compiler_rewrite_with_warnings(ordinary, query.as_ptr()),
            ] {
                assert!(!result.error.is_null() && result.sql.is_null());
                warnings::sqlctx_free_diagnostics_result(result);
            }
            for result in [
                warnings::sqlctx_snapshot_rewrite_with_warnings_native(snapshot.as_ptr(), query.as_ptr()),
                warnings::sqlctx_compiler_rewrite_with_warnings(native, query.as_ptr()),
            ] {
                assert!(result.error.is_null());
                assert!(unsafe { CStr::from_ptr(result.sql) }.to_str().unwrap().contains(marker));
                warnings::sqlctx_free_diagnostics_result(result);
            }
            let report = explain::sqlctx_snapshot_plan_explanation(snapshot.as_ptr(), query.as_ptr());
            assert!(!report.error.is_null() && report.sql.is_null());
            explain::sqlctx_free_plan_explanation(report);
            let report = explain::sqlctx_snapshot_plan_explanation_native(snapshot.as_ptr(), query.as_ptr());
            assert!(report.error.is_null());
            assert!(unsafe { CStr::from_ptr(report.sql) }.to_str().unwrap().contains(marker));
            explain::sqlctx_free_plan_explanation(report);
        }
        let query =
            CString::new("SELECT region, AGGREGATE(revenue) FROM sales GROUP BY region").unwrap();
        assert_eq!(
            take(sqlctx_compiler_rewrite(ordinary, query.as_ptr())).unwrap(),
            take(sqlctx_compiler_rewrite(native, query.as_ptr())).unwrap(),
        );
        let error = QueryRewriter::new(&graph)
            .with_native_measure_helpers()
            .rewrite_with_dialect(
                "SELECT AGGREGATE(revenue) FILTER (WHERE region='west') FROM sales",
                polyglot_sql::DialectType::PostgreSQL,
            )
            .unwrap_err();
        assert!(error.to_string().contains("DuckDB host"));
        sqlctx_compiler_free(ordinary);
        sqlctx_compiler_free(native);
    }

    #[test]
    fn compiler_reports_invalid_snapshots_and_null_handles() {
        let snapshot = CString::new("{\"version\":99}").unwrap();
        let mut error = ptr::null_mut();
        assert!(sqlctx_compiler_create(snapshot.as_ptr(), &mut error).is_null());
        assert!(!error.is_null());
        sqlctx_free(error);
        let result = sqlctx_compiler_rewrite(ptr::null(), ptr::null());
        assert!(!result.error.is_null());
        super::super::super::sqlctx_free_result(result);
        sqlctx_compiler_free(ptr::null_mut());
    }

    #[test]
    fn model_local_derived_metrics_do_not_depend_on_unrelated_names() {
        for formula in ["revenue / order_count", "o2.revenue / o2.order_count"] {
            let (source, _) = apply("", "", "model", &format!(
                "MODEL o2 FROM orders (\n sum(amount) AS revenue\n count(*) AS order_count\n {formula} AS aov\n)"
            ), false).unwrap();
            let before = rewrite_graph(
                &Snapshot::parse(&source).unwrap().into_graph().unwrap(),
                "SELECT aov FROM o2",
            )
            .unwrap();
            assert!(before.contains("SUM("), "{before}");
            assert!(before.contains("COUNT("), "{before}");
            let (source, _) = apply(&source, "o2", "model",
                "MODEL o3 FROM other_orders (\n sum(other_amount) AS revenue\n count(*) AS order_count\n)", false).unwrap();
            let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
            assert_eq!(rewrite_graph(&graph, "SELECT aov FROM o2").unwrap(), before);
            let (source, _) = apply(
                &source,
                "o2",
                "item",
                &format!("METRIC o2.standalone (type derived, sql '{formula}')"),
                false,
            )
            .unwrap();
            let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
            let standalone = rewrite_graph(&graph, "SELECT standalone FROM o2").unwrap();
            assert!(standalone.contains("SUM("), "{standalone}");
            assert!(!standalone.contains("other_amount"), "{standalone}");
            if formula.starts_with("o2.") {
                let (source, _) = apply(
                    &source,
                    "o2",
                    "item",
                    &format!("METRIC o2.shorthand AS {formula}"),
                    false,
                )
                .unwrap();
                let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
                let shorthand = rewrite_graph(&graph, "SELECT shorthand FROM o2").unwrap();
                assert!(shorthand.contains("SUM("), "{shorthand}");
                assert!(shorthand.contains("COUNT("), "{shorthand}");
                assert!(!shorthand.contains("other_amount"), "{shorthand}");
            }
        }
    }

    #[test]
    fn standalone_physical_scalar_metrics_keep_row_expression_semantics() {
        let (source, active) = apply(
            "",
            "",
            "model",
            "MODEL o2 FROM orders (\n sum(amount) AS revenue\n)",
            false,
        )
        .unwrap();
        for formula in [
            "amount * 2",
            "o2.amount * 2",
            "revenue * 2",
            "o2.undeclared_physical_column * 2",
        ] {
            let (source, _) = apply(
                &source,
                &active,
                "item",
                &format!("METRIC o2.raw_expression AS {formula}"),
                false,
            )
            .unwrap();
            let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
            let metric = graph
                .get_model("o2")
                .unwrap()
                .get_metric("raw_expression")
                .unwrap();
            assert_eq!(metric.r#type, crate::core::MetricType::Simple);
            assert_eq!(metric.agg, Some(crate::core::Aggregation::Expression));
        }
    }

    #[test]
    fn derived_ddl_rejects_missing_owner_metrics_before_publication() {
        let (source, active) = apply(
            "",
            "",
            "model",
            "MODEL o2 FROM orders (\n sum(amount) AS revenue\n)",
            false,
        )
        .unwrap();
        let result = apply(
            &source,
            &active,
            "item",
            "METRIC o2.invalid (type derived, sql 'o2.missing / o2.revenue')",
            false,
        );
        assert!(result.is_err(), "missing derived dependency was accepted");
        assert!(result.unwrap_err().contains("Unknown metric 'o2.missing'"));
        assert!(rewrite_graph(
            &Snapshot::parse(&source).unwrap().into_graph().unwrap(),
            "SELECT revenue FROM o2"
        )
        .is_ok());
        let (aggregate_source, _) = apply(
            &source,
            &active,
            "item",
            "METRIC o2.aggregate_input (type derived, sql 'SUM(o2.amount) * 2')",
            false,
        )
        .unwrap();
        assert!(rewrite_graph(
            &Snapshot::parse(&aggregate_source)
                .unwrap()
                .into_graph()
                .unwrap(),
            "SELECT aggregate_input FROM o2"
        )
        .is_ok());
    }

    #[test]
    fn model_files_keep_forward_metric_declarations() {
        let (source, _) = apply(
            "",
            "",
            "model",
            "
            MODEL (name o2, table orders);
            METRIC (name aov, type derived, sql 'o2.revenue / o2.order_count');
            METRIC revenue AS SUM(amount);
            METRIC order_count AS COUNT(*);
        ",
            false,
        )
        .unwrap();
        let graph = Snapshot::parse(&source).unwrap().into_graph().unwrap();
        let sql = rewrite_graph(&graph, "SELECT aov FROM o2").unwrap();
        assert!(sql.contains("SUM(") && sql.contains("COUNT("), "{sql}");
    }
}
