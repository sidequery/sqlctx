use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

fn unique_temp_dir(prefix: &str) -> PathBuf {
    let mut dir = std::env::temp_dir();
    let suffix = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("system time should be valid")
        .as_nanos();
    dir.push(format!("{prefix}_{suffix}"));
    fs::create_dir_all(&dir).expect("temp dir should be created");
    dir
}

fn is_expected_workbench_unavailable_error(stderr: &str) -> bool {
    stderr.contains("workbench requires the crate feature 'workbench-tui'")
        || stderr.contains("workbench requires an interactive terminal (TTY)")
}

fn write_retail_fixture(dir: &std::path::Path) -> PathBuf {
    let models_path = dir.join("retail.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: status
        type: categorical
      - name: customer_id
        type: numeric
    metrics:
      - name: revenue
        agg: sum
        sql: amount
      - name: order_count
        agg: count
    relationships:
      - name: customers
        type: many_to_one
        foreign_key: customer_id
  - name: customers
    table: customers
    primary_key: id
    dimensions:
      - name: country
        type: categorical
metrics:
  - name: revenue_per_order
    type: ratio
    numerator: revenue
    denominator: order_count
"#,
    )
    .expect("retail fixture should be written");
    models_path
}

#[test]
fn cli_help_lists_core_commands() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("--help")
        .output()
        .expect("sqlctx binary should run");

    assert!(
        output.status.success(),
        "help command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("compile"));
    assert!(stdout.contains("rewrite"));
    assert!(stdout.contains("validate"));
    assert!(stdout.contains("run"));
    assert!(stdout.contains("preagg"));
    assert!(stdout.contains("workbench"));
    assert!(stdout.contains("serve"));
    assert!(stdout.contains("mcp-serve"));
    assert!(stdout.contains("lsp"));
}

#[test]
fn cli_workbench_reports_expected_unavailable_status() {
    let dir = unique_temp_dir("sqlctx_cli_workbench_unavailable");
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("workbench")
        .arg(&dir)
        .output()
        .expect("workbench command should run");

    assert!(
        !output.status.success(),
        "workbench command should fail in non-interactive smoke test mode"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        is_expected_workbench_unavailable_error(&stderr),
        "unexpected stderr: {stderr}"
    );
    assert!(
        stderr.contains(&format!("models={}", dir.display())),
        "unexpected stderr: {stderr}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_workbench_autodiscovers_data_db_connection() {
    let dir = unique_temp_dir("sqlctx_cli_workbench_auto_db");
    let data_dir = dir.join("data");
    fs::create_dir_all(&data_dir).expect("data dir should be created");
    let db_path = data_dir.join("warehouse.db");
    fs::write(&db_path, []).expect("placeholder db file should be created");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("workbench")
        .arg(&dir)
        .output()
        .expect("workbench command should run");

    assert!(
        !output.status.success(),
        "workbench command should fail in non-interactive smoke test mode"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        is_expected_workbench_unavailable_error(&stderr),
        "unexpected stderr: {stderr}"
    );
    let expected_connection = format!("connection=duckdb://{}", db_path.to_string_lossy());
    assert!(
        stderr.contains(&expected_connection),
        "unexpected stderr: {stderr}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_workbench_demo_resolves_connection() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("workbench")
        .arg("--demo")
        .output()
        .expect("workbench demo command should run");

    assert!(
        !output.status.success(),
        "workbench command should fail in non-interactive smoke test mode"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        is_expected_workbench_unavailable_error(&stderr),
        "unexpected stderr: {stderr}"
    );
    assert!(stderr.contains("demo=true"), "unexpected stderr: {stderr}");
    assert!(
        stderr.contains("connection=duckdb:///"),
        "unexpected stderr: {stderr}"
    );
}

#[test]
fn cli_tree_alias_requires_directory_positional() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("tree")
        .output()
        .expect("tree command should run");

    assert!(
        !output.status.success(),
        "tree command should fail without required directory"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("tree requires exactly one positional models directory"),
        "unexpected stderr: {stderr}"
    );
}

#[test]
fn cli_tree_alias_forwards_to_workbench_unavailable_status() {
    let dir = unique_temp_dir("sqlctx_cli_tree_alias_unavailable");
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("tree")
        .arg(&dir)
        .output()
        .expect("tree command should run");

    assert!(
        !output.status.success(),
        "tree command should fail in non-interactive smoke test mode"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("tree is deprecated; use 'workbench'"),
        "unexpected stderr: {stderr}"
    );
    assert!(
        is_expected_workbench_unavailable_error(&stderr),
        "unexpected stderr: {stderr}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_serve_alias_is_recognized() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("serve")
        .output()
        .expect("serve alias should run");

    assert!(
        !output.status.success(),
        "serve should fail without runtime-server feature in default test build"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("server requires the crate feature 'runtime-server'"),
        "unexpected stderr: {stderr}"
    );
}

#[test]
fn cli_mcp_serve_alias_is_recognized() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("mcp-serve")
        .output()
        .expect("mcp-serve alias should run");

    assert!(
        !output.status.success(),
        "mcp-serve should fail without mcp-server feature in default test build"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("mcp requires the crate feature 'mcp-server'"),
        "unexpected stderr: {stderr}"
    );
}

#[test]
fn cli_applies_native_user_attributes_in_structured_and_sql_queries() {
    let dir = unique_temp_dir("sqlctx_cli_user_attributes");
    let models = dir.join("model.yml");
    fs::write(
        &models,
        r#"
models:
  - name: orders
    table: raw_orders
    security:
      row_filters: ["tenant_id = {{ user.tenant }}"]
    invariant_filters: ["not deleted"]
    metrics: [{name: revenue, agg: sum, sql: amount}]
"#,
    )
    .unwrap();
    let attributes = dir.join("attributes.json");
    fs::write(&attributes, r#"{"tenant":42}"#).unwrap();
    for command in ["compile", "validate", "query", "rewrite"] {
        let mut cli = Command::new(env!("CARGO_BIN_EXE_sqlctx"));
        cli.args([command, "--models"]).arg(&models);
        if matches!(command, "compile" | "validate") {
            cli.args(["--metric", "orders.revenue"]);
        } else {
            cli.args(["--sql", "select revenue from orders"]);
            if command == "query" {
                cli.arg("--dry-run");
            }
        }
        assert!(!cli.output().unwrap().status.success());
        let result = cli
            .arg("--user-attrs-file")
            .arg(&attributes)
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let sql = String::from_utf8_lossy(&result.stdout);
        if command == "validate" {
            assert_eq!(sql.trim(), "ok");
            continue;
        }
        for fragment in ["tenant_id", "42", "deleted"] {
            assert!(sql.contains(fragment), "{sql}");
        }
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn cli_plain_validation_checks_caller_filters_before_compilation() {
    let dir = unique_temp_dir("sqlctx_cli_required_filters");
    let models = dir.join("events.yml");
    fs::write(
        &models,
        r#"
models:
  - name: events
    table: events
    required_filters: [event_date]
    dimensions: [{name: event_date, type: time}]
    metrics: [{name: count, agg: count}]
"#,
    )
    .unwrap();
    let mut cli = Command::new(env!("CARGO_BIN_EXE_sqlctx"));
    cli.args(["validate", "--models"])
        .arg(&models)
        .args(["--metric", "events.count"]);
    let denied = cli.output().unwrap();
    assert!(!denied.status.success());
    assert!(String::from_utf8_lossy(&denied.stderr).contains("must filter events.event_date"));
    let allowed = cli
        .args(["--filter", "events.event_date >= '2024-01-01'"])
        .output()
        .unwrap();
    assert!(
        allowed.status.success(),
        "{}",
        String::from_utf8_lossy(&allowed.stderr)
    );
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn cli_compiles_and_validates_named_queries_from_a_directory() {
    let dir = unique_temp_dir("sqlctx_cli_named_contracts");
    write_retail_fixture(&dir);
    fs::write(
        dir.join("catalog.yml"),
        r#"
explores:
  - name: sales
    model: orders
    allowed_metrics: [revenue]
    default_metrics: [revenue]
    filters: ["status = 'paid'"]
    default_limit: 4
saved_queries:
  - name: recent
    explore: sales
    metrics: [revenue]
    limit: 2
table_calculations:
  - {name: doubled, type: formula, expression: '${revenue} * 2'}
"#,
    )
    .unwrap();
    let invoke = |command: &str, args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_sqlctx"))
            .args([command, "--models"])
            .arg(&dir)
            .args(args)
            .output()
            .unwrap()
    };
    for (args, limit) in [
        (["--explore", "sales"], "LIMIT 4"),
        (["--saved-query", "recent"], "LIMIT 2"),
    ] {
        let validation = invoke("validate", &args);
        assert!(
            validation.status.success(),
            "{}",
            String::from_utf8_lossy(&validation.stderr)
        );
        let compiled = invoke(
            "compile",
            &[args[0], args[1], "--table-calculation", "doubled"],
        );
        assert!(
            compiled.status.success(),
            "{}",
            String::from_utf8_lossy(&compiled.stderr)
        );
        let sql = String::from_utf8_lossy(&compiled.stdout);
        assert!(
            sql.contains("'paid'") && sql.contains(limit) && sql.contains("doubled"),
            "{sql}"
        );
    }
    for command in ["compile", "validate"] {
        let rejected = invoke(command, &["--saved-query", "recent", "--offset", "0"]);
        assert!(!rejected.status.success());
        assert!(String::from_utf8_lossy(&rejected.stderr).contains("immutable"));
    }
    assert!(invoke("validate", &[]).status.success());
    for (definition, missing) in [
        ("explores: [{name: broken, model: orders, allowed_metrics: [missing_metric]}]", "missing_metric"),
        ("saved_queries: [{name: broken, explore: missing_explore}]", "missing_explore"),
        ("saved_queries: [{name: broken, metrics: [orders.revenue], segments: [orders.missing_segment]}]", "missing_segment"),
    ] {
        fs::write(dir.join("invalid.yml"), definition).unwrap();
        let validation = invoke("validate", &[]);
        assert!(!validation.status.success());
        assert!(String::from_utf8_lossy(&validation.stderr).contains(missing));
        assert!(invoke("compile", &["--saved-query", "recent"]).status.success());
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn cli_compile_accepts_yaml_model_file() {
    let dir = unique_temp_dir("sqlctx_cli_smoke");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("compile")
        .arg("--models")
        .arg(&models_path)
        .arg("--metric")
        .arg("orders.revenue")
        .arg("--dimension")
        .arg("orders.status")
        .output()
        .expect("compile command should run");

    assert!(
        output.status.success(),
        "compile command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("SELECT"), "unexpected SQL output: {stdout}");
    assert!(stdout.contains("SUM("), "unexpected SQL output: {stdout}");

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_info_lists_model_summary() {
    let dir = unique_temp_dir("sqlctx_cli_info");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("info")
        .arg("--models")
        .arg(&models_path)
        .output()
        .expect("info command should run");

    assert!(
        output.status.success(),
        "info command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("Semantic Layer:"));
    assert!(stdout.contains("- orders"));
    assert!(stdout.contains("Dimensions: 1"));
    assert!(stdout.contains("Metrics: 1"));

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_query_dry_run_rewrites_sql() {
    let dir = unique_temp_dir("sqlctx_cli_query_dry_run");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("query")
        .arg("--models")
        .arg(&models_path)
        .arg("--sql")
        .arg("SELECT orders.revenue, orders.status FROM orders")
        .arg("--dry-run")
        .output()
        .expect("query command should run");

    assert!(
        output.status.success(),
        "query command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("SELECT"), "unexpected SQL output: {stdout}");
    assert!(stdout.contains("SUM("), "unexpected SQL output: {stdout}");
    assert!(
        stdout.contains("GROUP BY"),
        "unexpected SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_rewrite_covers_representative_relationship_query() {
    let dir = unique_temp_dir("sqlctx_cli_rewrite_retail");
    let models_path = write_retail_fixture(&dir);

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("rewrite")
        .arg("--models")
        .arg(&models_path)
        .arg("--sql")
        .arg(
            "SELECT orders.revenue, customers.country FROM orders \
             WHERE customers.country = 'US' \
             ORDER BY orders.revenue DESC LIMIT 5",
        )
        .output()
        .expect("rewrite command should run");

    assert!(
        output.status.success(),
        "rewrite command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("SUM("), "unexpected SQL output: {stdout}");
    assert!(stdout.contains("JOIN"), "unexpected SQL output: {stdout}");
    assert!(
        stdout.contains("country"),
        "unexpected SQL output: {stdout}"
    );
    assert!(
        stdout.contains("ORDER BY"),
        "unexpected SQL output: {stdout}"
    );
    assert!(
        stdout.contains("LIMIT 5"),
        "unexpected SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_compile_covers_top_level_ratio_metric_fixture() {
    let dir = unique_temp_dir("sqlctx_cli_compile_ratio");
    let models_path = write_retail_fixture(&dir);

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("compile")
        .arg("--models")
        .arg(&models_path)
        .arg("--metric")
        .arg("revenue_per_order")
        .arg("--dimension")
        .arg("customers.country")
        .arg("--order-by")
        .arg("revenue_per_order DESC")
        .arg("--limit")
        .arg("10")
        .output()
        .expect("compile command should run");

    assert!(
        output.status.success(),
        "compile command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("SUM("), "unexpected SQL output: {stdout}");
    assert!(stdout.contains("COUNT("), "unexpected SQL output: {stdout}");
    assert!(stdout.contains("JOIN"), "unexpected SQL output: {stdout}");
    assert!(
        stdout.contains("ORDER BY"),
        "unexpected SQL output: {stdout}"
    );
    assert!(
        stdout.contains("LIMIT 10"),
        "unexpected SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_apply_writes_recommendations_to_model_files() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_apply");
    let models_dir = dir.join("models");
    fs::create_dir_all(&models_dir).expect("models dir should be created");
    let models_path = models_dir.join("orders.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: created_at
        type: time
      - name: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"#,
    )
    .expect("models file should be written");
    let queries_path = dir.join("queries.sql");
    fs::write(
        &queries_path,
        "select * from orders -- sqlctx: models=orders metrics=orders.revenue dimensions=orders.created_at,orders.status granularities=day\n\
select * from orders -- sqlctx: models=orders metrics=orders.revenue dimensions=orders.created_at,orders.status granularities=day\n",
    )
    .expect("queries file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("apply")
        .arg("--models")
        .arg(&models_dir)
        .arg("--queries-file")
        .arg(&queries_path)
        .arg("--min-query-count")
        .arg("1")
        .arg("--min-benefit-score")
        .arg("0")
        .output()
        .expect("preagg apply command should run");

    assert!(
        output.status.success(),
        "preagg apply command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let updated = fs::read_to_string(&models_path).expect("updated model file should be readable");
    assert!(
        updated.contains("pre_aggregations"),
        "missing pre_aggregations in updated model file: {updated}"
    );
    assert!(
        updated.contains("day_created_at_status_revenue"),
        "missing expected generated pre-aggregation name: {updated}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_apply_resumes_one_generation_across_nested_files() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_resume");
    let root = dir.join("models");
    fs::create_dir_all(root.join("nested")).unwrap();
    let orders = root.join("nested/orders.yml");
    let returns = root.join("returns.yaml");
    let marker = root.join(".sqlctx-apply.pending");
    let queries = dir.join("queries.sql");
    let model = |name: &str| {
        format!(
            "models:
- name: {name}
  table: {name}
  primary_key: id
  dimensions:
  - name: status
    type: categorical
  metrics:
  - name: revenue
    agg: sum
    sql: amount
"
        )
    };
    let query = |name: &str| {
        format!(
            "select * from {name} -- sqlctx: models={name} metrics={name}.revenue dimensions={name}.status\n"
        )
    };
    let all = query("orders") + ";\n" + &query("returns");
    fs::write(&queries, &all).unwrap();
    fs::write(&orders, model("orders")).unwrap();
    fs::write(&returns, model("returns")).unwrap();
    let apply = |path: &std::path::Path| {
        Command::new(env!("CARGO_BIN_EXE_sqlctx"))
            .args(["preagg", "apply", "--models"])
            .arg(path)
            .arg("--queries-file")
            .arg(&queries)
            .args(["--min-query-count", "1", "--min-benefit-score", "0"])
            .output()
            .unwrap()
    };

    // Planning failures must leave the whole batch untouched.
    let duplicate = root.join("duplicate.yml");
    fs::write(&duplicate, model("returns")).unwrap();
    assert!(!apply(&root).status.success());
    assert_eq!(fs::read_to_string(&orders).unwrap(), model("orders"));
    fs::remove_file(duplicate).unwrap();
    let output = apply(&root);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let after_orders = fs::read_to_string(&orders).unwrap();
    let after_returns = fs::read_to_string(&returns).unwrap();
    assert!(after_orders.contains("pre_aggregations"));
    assert!(after_returns.contains("pre_aggregations"));
    assert!(!marker.exists());

    // Force the actual publisher to fail after replacing the first file.
    // The editor's save must survive, already-written files roll back cleanly,
    // and no orphaned journal remains (TLA+ RecommendationApply::Rollback).
    fs::write(&orders, model("orders")).unwrap();
    fs::write(&returns, model("returns")).unwrap();
    let batch = sqlctx::config::YamlBatch::open(&root, false).unwrap();
    let updates = [
        (orders.canonicalize().unwrap(), after_orders.clone()),
        (returns.canonicalize().unwrap(), after_returns.clone()),
    ]
    .into_iter()
    .collect();
    fs::write(&returns, "# edited").unwrap();
    assert!(batch.publish(updates).is_err());
    assert_eq!(fs::read_to_string(&returns).unwrap(), "# edited");
    assert_eq!(fs::read_to_string(&orders).unwrap(), model("orders"));
    assert!(!marker.exists());

    // Now simulate an abrupt mid-publish crash after writing `orders` but before
    // `returns`, leaving `.sqlctx-apply.pending` on disk for crash-recovery checks.
    fs::write(&orders, &after_orders).unwrap();
    fs::write(&returns, model("returns")).unwrap();
    let canonical_root = root.canonicalize().unwrap();
    let rel_orders = orders
        .canonicalize()
        .unwrap()
        .strip_prefix(&canonical_root)
        .unwrap()
        .to_string_lossy()
        .replace('\\', "/");
    let rel_returns = returns
        .canonicalize()
        .unwrap()
        .strip_prefix(&canonical_root)
        .unwrap()
        .to_string_lossy()
        .replace('\\', "/");
    let crash_journal = serde_json::json!({
        "version": 1,
        "files": [
            {"path": rel_orders, "original": model("orders"), "rendered": after_orders},
            {"path": rel_returns, "original": model("returns"), "rendered": after_returns}
        ]
    });
    fs::write(&marker, serde_json::to_vec(&crash_journal).unwrap()).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&marker, fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(marker.metadata().unwrap().permissions().mode() & 0o077, 0);
    }
    // Readers see a single old generation while the crash journal is pending.
    let before = sqlctx::load_from_directory(&root).unwrap();
    for name in ["orders", "returns"] {
        assert!(before.get_model(name).unwrap().pre_aggregations.is_empty());
    }
    assert!(sqlctx::load_from_file(&orders)
        .unwrap()
        .get_model("orders")
        .unwrap()
        .pre_aggregations
        .is_empty());
    assert!(sqlctx::config::YamlBatch::open(&root.join("nested"), false).is_err());
    // A single file beside the marker cannot complete a batch on its own,
    // even if its physical changes were already published.
    fs::write(&returns, &after_returns).unwrap();
    assert!(sqlctx::config::YamlBatch::open(&returns, false).is_err());
    assert!(marker.exists());
    assert!(sqlctx::load_from_file(&returns)
        .unwrap()
        .get_model("returns")
        .unwrap()
        .pre_aggregations
        .is_empty());
    fs::write(&returns, model("returns")).unwrap();
    assert!(!apply(&orders).status.success());
    let dry_run = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .args(["preagg", "apply", "--models"])
        .arg(&root)
        .arg("--queries-file")
        .arg(&queries)
        .args([
            "--min-query-count",
            "1",
            "--min-benefit-score",
            "0",
            "--dry-run",
        ])
        .output()
        .unwrap();
    assert!(dry_run.status.success());
    assert!(String::from_utf8_lossy(&dry_run.stderr).contains("Would add 2"));
    fs::write(&queries, query("orders")).unwrap();
    assert!(!apply(&root).status.success());
    assert!(marker.exists());
    assert_eq!(fs::read_to_string(&returns).unwrap(), model("returns"));

    // A third version fails closed. A matching retry keeps the editor's save.
    let edited = after_orders + "\n# editor save\n";
    fs::write(&orders, &edited).unwrap();
    assert!(sqlctx::load_from_directory(&root).is_err());
    fs::write(&queries, all).unwrap();
    let retry = apply(&root);
    assert!(
        retry.status.success(),
        "{}",
        String::from_utf8_lossy(&retry.stderr)
    );
    assert_eq!(fs::read_to_string(&orders).unwrap(), edited);
    assert_eq!(fs::read_to_string(&returns).unwrap(), after_returns);
    assert!(!marker.exists());
    let after = sqlctx::load_from_directory(&root).unwrap();
    for name in ["orders", "returns"] {
        assert_eq!(after.get_model(name).unwrap().pre_aggregations.len(), 1);
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn cli_preagg_apply_dry_run_does_not_modify_model_files() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_apply_dry_run");
    let models_dir = dir.join("models");
    fs::create_dir_all(&models_dir).expect("models dir should be created");
    let models_path = models_dir.join("orders.yml");
    let original = r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: created_at
        type: time
      - name: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"#;
    fs::write(&models_path, original).expect("models file should be written");
    let queries_path = dir.join("queries.sql");
    fs::write(
        &queries_path,
        "select * from orders -- sqlctx: models=orders metrics=orders.revenue dimensions=orders.created_at,orders.status granularities=day\n\
select * from orders -- sqlctx: models=orders metrics=orders.revenue dimensions=orders.created_at,orders.status granularities=day\n",
    )
    .expect("queries file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("apply")
        .arg("--models")
        .arg(&models_dir)
        .arg("--queries-file")
        .arg(&queries_path)
        .arg("--min-query-count")
        .arg("1")
        .arg("--min-benefit-score")
        .arg("0")
        .arg("--dry-run")
        .output()
        .expect("preagg apply dry-run command should run");

    assert!(
        output.status.success(),
        "preagg apply dry-run command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let updated = fs::read_to_string(&models_path).expect("model file should be readable");
    assert_eq!(updated, original);

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_recommend_connection_mode_requires_adbc_feature() {
    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("recommend")
        .arg("--connection")
        .arg("snowflake://account/db/schema")
        .output()
        .expect("preagg recommend command should run");

    assert!(
        !output.status.success(),
        "preagg recommend connection mode should fail in smoke environment"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    if cfg!(feature = "adbc-exec") {
        assert!(
            stderr.contains("preagg recommend: failed to fetch query history via ADBC"),
            "unexpected stderr: {stderr}"
        );
    } else {
        assert!(
            stderr.contains(
                "preagg recommend: query-history mode requires the crate feature 'adbc-exec'"
            ),
            "unexpected stderr: {stderr}"
        );
    }
}

#[test]
fn cli_preagg_apply_connection_mode_requires_adbc_feature() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_apply_connection_mode");
    let models_dir = dir.join("models");
    fs::create_dir_all(&models_dir).expect("models dir should be created");
    let models_path = models_dir.join("orders.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("apply")
        .arg("--models")
        .arg(&models_dir)
        .arg("--connection")
        .arg("snowflake://account/db/schema")
        .output()
        .expect("preagg apply command should run");

    assert!(
        !output.status.success(),
        "preagg apply connection mode should fail in smoke environment"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    if cfg!(feature = "adbc-exec") {
        assert!(
            stderr.contains("preagg apply: failed to fetch query history via ADBC"),
            "unexpected stderr: {stderr}"
        );
    } else {
        assert!(
            stderr.contains(
                "preagg apply: query-history mode requires the crate feature 'adbc-exec'"
            ),
            "unexpected stderr: {stderr}"
        );
    }

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_migrator_generate_models_bootstrap_writes_outputs() {
    let dir = unique_temp_dir("sqlctx_cli_migrator_bootstrap");
    let queries_path = dir.join("queries.sql");
    fs::write(
        &queries_path,
        "select orders.status, sum(orders.amount) as revenue from orders group by orders.status\n",
    )
    .expect("queries file should be written");
    let output_dir = dir.join("generated");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("migrator")
        .arg("--queries")
        .arg(&queries_path)
        .arg("--generate-models")
        .arg(&output_dir)
        .output()
        .expect("migrator bootstrap command should run");

    assert!(
        output.status.success(),
        "migrator bootstrap command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let model_file = output_dir.join("models").join("orders.yml");
    assert!(model_file.exists(), "expected generated model file");
    let model_content = fs::read_to_string(&model_file).expect("model file should be readable");
    assert!(
        model_content.contains("model:"),
        "unexpected model YAML: {model_content}"
    );
    assert!(
        model_content.contains("name: orders"),
        "unexpected model YAML: {model_content}"
    );
    assert!(
        model_content.contains("sum_amount"),
        "missing expected inferred metric: {model_content}"
    );

    let rewritten_file = output_dir.join("rewritten_queries").join("query_1.sql");
    assert!(rewritten_file.exists(), "expected rewritten query file");

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_migrator_coverage_mode_reports_totals() {
    let dir = unique_temp_dir("sqlctx_cli_migrator_coverage");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");
    let queries_path = dir.join("queries.sql");
    fs::write(
        &queries_path,
        "select orders.status, sum(orders.amount) as revenue from orders group by orders.status\n",
    )
    .expect("queries file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("migrator")
        .arg("--models")
        .arg(&models_path)
        .arg("--queries")
        .arg(&queries_path)
        .output()
        .expect("migrator coverage command should run");

    assert!(
        output.status.success(),
        "migrator coverage command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("Total Queries: 1"),
        "unexpected output: {stdout}"
    );
    assert!(
        stdout.contains("Rewritable: 1"),
        "unexpected output: {stdout}"
    );
    assert!(
        stdout.contains("Coverage: 100.0%"),
        "unexpected output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_validate_definition_mode_with_verbose_uses_positional_models_path() {
    let dir = unique_temp_dir("sqlctx_cli_validate_verbose");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("validate")
        .arg(&models_path)
        .arg("--verbose")
        .output()
        .expect("validate command should run");

    assert!(
        output.status.success(),
        "validate command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("Validation passed"),
        "unexpected output: {stdout}"
    );
    assert!(stdout.contains("Models: 1"), "unexpected output: {stdout}");
    assert!(stdout.contains("- orders"), "unexpected output: {stdout}");

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_validate_query_reference_mode_remains_supported() {
    let dir = unique_temp_dir("sqlctx_cli_validate_refs");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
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
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("validate")
        .arg("--models")
        .arg(&models_path)
        .arg("--metric")
        .arg("orders.revenue")
        .arg("--dimension")
        .arg("orders.status")
        .output()
        .expect("validate command should run");

    assert!(
        output.status.success(),
        "validate reference mode failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("ok"), "unexpected output: {stdout}");

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[cfg(feature = "adbc-exec")]
#[test]
fn cli_preagg_refresh_duckdb_rollback_and_retry() {
    use sqlctx::{execute_with_adbc, AdbcExecutionRequest, AdbcValue};
    let Ok(driver) = std::env::var("SQLCTX_TEST_ADBC_DUCKDB_DRIVER") else {
        eprintln!("skipping DuckDB refresh test: SQLCTX_TEST_ADBC_DUCKDB_DRIVER is not set");
        return;
    };
    let dir = unique_temp_dir("sqlctx_refresh_atomic");
    let path = dir.join("db.duckdb");
    let models = dir.join("models.yml");
    fs::write(
        &models,
        r#"
models:
  - name: orders
    table: orders
    primary_key: id
    dimensions: [{name: dt, type: time}]
    metrics: [{name: revenue, agg: sum, sql: amount}]
    pre_aggregations:
      - {name: daily, time_dimension: dt, granularity: day, measures: [revenue]}
"#,
    )
    .unwrap();
    let sql = |statement: &str| {
        execute_with_adbc(AdbcExecutionRequest {
            driver: driver.clone(),
            uri: Some(path.display().to_string()),
            entrypoint: Some("duckdb_adbc_init".into()),
            sql: statement.into(),
            database_options: vec![],
            connection_options: vec![],
        })
        .unwrap()
        .rows
    };
    let refresh = |mode: &str, execute: bool| {
        Command::new(env!("CARGO_BIN_EXE_sqlctx"))
            .args(["preagg", "refresh", "--models"])
            .arg(&models)
            .args([
                "--mode",
                mode,
                "--driver",
                &driver,
                "--entrypoint",
                "duckdb_adbc_init",
                "--uri",
            ])
            .arg(&path)
            .args(execute.then_some("--execute"))
            .output()
            .unwrap()
    };
    sql("create table orders as select date '2026-01-01' as dt, 500 as amount");
    sql("create table orders_preagg_daily(dt_day date, revenue_raw tinyint)");
    sql("insert into orders_preagg_daily values ('2026-01-01', 10)");
    sql("create table orders_preagg_daily__refresh_tmp as select 42 as v");
    let dry_run = refresh("merge", false);
    assert!(dry_run.status.success());
    let failed = refresh("merge", true);
    assert!(!failed.status.success());
    let stdout = String::from_utf8_lossy(&dry_run.stdout);
    assert!(stdout.contains("BEGIN TRANSACTION;"));
    // Independent refreshes must use different staging tables. Compare the
    // complete plans after substituting just the name each plan declared.
    let dry_plan = stdout.split("dry-run:").next().unwrap().trim();
    let executed = String::from_utf8_lossy(&failed.stdout);
    let stage =
        regex::Regex::new(r"CREATE TEMP TABLE (sqlctx_refresh_stage_[0-9a-f]{16}) AS").unwrap();
    let dry_name = &stage.captures(dry_plan).unwrap()[1];
    let executed_name = &stage.captures(&executed).unwrap()[1];
    assert_ne!(dry_name, executed_name);
    assert_eq!(dry_plan, executed.trim().replace(executed_name, dry_name));
    let read =
        || sql("select cast(revenue_raw as bigint) from orders_preagg_daily order by dt_day");
    assert_eq!(read(), vec![vec![AdbcValue::I64(10)]]);
    sql("update orders set amount=20");
    sql("insert into orders values ('2026-01-02', 30)");
    for mode in ["merge", "incremental", "incremental"] {
        let result = refresh(mode, true);
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert_eq!(
            read(),
            vec![vec![AdbcValue::I64(20)], vec![AdbcValue::I64(30)]]
        );
        if mode == "merge" {
            let stdout = String::from_utf8_lossy(&result.stdout);
            let statements = stdout.lines().filter(|line| line.ends_with(';')).count();
            assert!(statements > 1);
            assert!(stdout.contains(&format!("with {statements} SQL statement(s)")));
        }
    }
    assert_eq!(
        sql("select v from orders_preagg_daily__refresh_tmp"),
        vec![vec![AdbcValue::I64(42)]]
    );
    let config = fs::read_to_string(&models).unwrap();
    fs::write(
        &models,
        config.replace(
            "measures: [revenue]}",
            "measures: [revenue], refresh_key: {incremental: true, update_window: '1 day'}}",
        ),
    )
    .unwrap();
    sql("update orders set amount = 25 where dt = date '2026-01-01'");
    for _ in 0..2 {
        let result = refresh("incremental", true);
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert_eq!(
            read(),
            vec![vec![AdbcValue::I64(25)], vec![AdbcValue::I64(30)]]
        );
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn cli_preagg_refresh_generates_sql_plan() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_refresh");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: order_date
        type: time
      - name: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    pre_aggregations:
      - name: daily_revenue
        time_dimension: order_date
        granularity: day
        measures: [revenue]
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("refresh")
        .arg("--models")
        .arg(&models_path)
        .arg("--model")
        .arg("orders")
        .arg("--name")
        .arg("daily_revenue")
        .arg("--mode")
        .arg("incremental")
        .arg("--from-watermark")
        .arg("2026-01-01")
        .output()
        .expect("preagg refresh command should run");

    assert!(
        output.status.success(),
        "preagg refresh command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("INSERT INTO orders_preagg_daily_revenue"),
        "unexpected refresh SQL output: {stdout}"
    );
    assert!(
        stdout.contains("order_date_day >= '2026-01-01'"),
        "unexpected refresh SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_refresh_engine_mode_generates_bigquery_ddl() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_engine");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: order_date
        type: time
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    pre_aggregations:
      - name: daily_revenue
        time_dimension: order_date
        granularity: day
        measures: [revenue]
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("refresh")
        .arg("--models")
        .arg(&models_path)
        .arg("--model")
        .arg("orders")
        .arg("--name")
        .arg("daily_revenue")
        .arg("--mode")
        .arg("engine")
        .arg("--dialect")
        .arg("bigquery")
        .arg("--refresh-every")
        .arg("2 hours")
        .output()
        .expect("preagg refresh engine command should run");

    assert!(
        output.status.success(),
        "preagg refresh engine command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("CREATE MATERIALIZED VIEW IF NOT EXISTS orders_preagg_daily_revenue"),
        "unexpected engine refresh SQL output: {stdout}"
    );
    assert!(
        stdout.contains("refresh_interval_minutes = 120"),
        "unexpected engine refresh SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_refresh_engine_mode_requires_dialect() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_engine_missing_dialect");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: order_date
        type: time
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    pre_aggregations:
      - name: daily_revenue
        time_dimension: order_date
        granularity: day
        measures: [revenue]
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("refresh")
        .arg("--models")
        .arg(&models_path)
        .arg("--model")
        .arg("orders")
        .arg("--name")
        .arg("daily_revenue")
        .arg("--mode")
        .arg("engine")
        .output()
        .expect("preagg refresh engine command should run");

    assert!(
        !output.status.success(),
        "preagg refresh engine command should fail without dialect"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("engine refresh mode requires --dialect"),
        "unexpected stderr: {stderr}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_refresh_defaults_to_incremental_when_refresh_key_is_incremental() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_default_incremental");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: order_date
        type: time
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    pre_aggregations:
      - name: daily_revenue
        time_dimension: order_date
        granularity: day
        measures: [revenue]
        refresh_key:
          incremental: true
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("refresh")
        .arg("--models")
        .arg(&models_path)
        .arg("--model")
        .arg("orders")
        .arg("--name")
        .arg("daily_revenue")
        .output()
        .expect("preagg refresh command should run");

    assert!(
        output.status.success(),
        "preagg refresh command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("mode=incremental"),
        "unexpected refresh mode output: {stdout}"
    );
    assert!(
        stdout.contains("INSERT INTO orders_preagg_daily_revenue"),
        "unexpected refresh SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}

#[test]
fn cli_preagg_refresh_defaults_to_full_without_incremental_refresh_key() {
    let dir = unique_temp_dir("sqlctx_cli_preagg_default_full");
    let models_path = dir.join("models.yml");
    fs::write(
        &models_path,
        r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: order_date
        type: time
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    pre_aggregations:
      - name: daily_revenue
        time_dimension: order_date
        granularity: day
        measures: [revenue]
"#,
    )
    .expect("models file should be written");

    let output = Command::new(env!("CARGO_BIN_EXE_sqlctx"))
        .arg("preagg")
        .arg("refresh")
        .arg("--models")
        .arg(&models_path)
        .arg("--model")
        .arg("orders")
        .arg("--name")
        .arg("daily_revenue")
        .output()
        .expect("preagg refresh command should run");

    assert!(
        output.status.success(),
        "preagg refresh command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("mode=full"),
        "unexpected refresh mode output: {stdout}"
    );
    assert!(
        stdout.contains("DELETE FROM orders_preagg_daily_revenue"),
        "unexpected refresh SQL output: {stdout}"
    );

    fs::remove_dir_all(&dir).expect("temp dir should be removed");
}
