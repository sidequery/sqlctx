use std::fs;
use std::path::{Path, PathBuf};

use serde::Deserialize;
use sqlctx::{OssieConsumerProfile, OssieForwardAdapter, OssieSerialization, OssieTarget};

#[derive(Debug, Deserialize)]
struct Manifest {
    cases: Vec<FixtureCase>,
}

#[derive(Debug, Deserialize)]
struct FixtureCase {
    id: String,
    input: String,
    serialization: String,
    expected: Expected,
}

#[derive(Debug, Deserialize)]
struct Expected {
    valid: bool,
    #[serde(default)]
    diagnostics: Vec<ExpectedDiagnostic>,
}

#[derive(Debug, Deserialize)]
struct ExpectedDiagnostic {
    code: String,
    instance_path: String,
}

fn fixture_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .join("tests/ossie-fixtures")
}

#[test]
fn released_column_free_calculation_requires_one_dataset() {
    for dataset_count in [1, 2] {
        let datasets: Vec<_> = (0..dataset_count)
            .map(|index| {
                serde_json::json!({
                    "name": format!("orders{index}"),
                    "source": format!("raw_orders{index}"),
                    "fields": [{"name": "id", "expression": {"dialects": [
                        {"dialect": "ANSI_SQL", "expression": "id"}
                    ]}}]
                })
            })
            .collect();
        let document = serde_json::json!({
            "version": "0.1.1",
            "semantic_model": [{
                "name": "shop",
                "datasets": datasets,
                "metrics": [{"name": "adjusted_count", "expression": {"dialects": [
                    {"dialect": "ANSI_SQL", "expression": "COUNT(*) + 1"}
                ]}}]
            }]
        });
        // Versioned 0.1.1 semantic_model documents now route through the strict
        // OssieForwardAdapter (sql_is_complete = true) and enforce sole-dataset ownership.
        let graph = sqlctx::load_from_string(&document.to_string()).unwrap();
        let metric = graph.get_metric("adjusted_count").unwrap();
        assert_eq!(metric.r#type, sqlctx::MetricType::Derived);
        assert!(metric.sql_is_complete);
        let result = sqlctx::SqlGenerator::new(&graph)
            .generate(&sqlctx::SemanticQuery::new().with_metrics(vec!["adjusted_count".into()]));
        if dataset_count == 1 {
            let sql = result.unwrap();
            assert!(sql.contains("COUNT(*)"), "{sql}");
            assert!(sql.contains("raw_orders0"), "{sql}");
        } else {
            assert!(result
                .unwrap_err()
                .to_string()
                .contains("metric.graph_scope.adjusted_count"));
        }

        // Legacy OsiAdapter also preserves sole-dataset ownership for column-free calculations.
        let legacy_graph = sqlctx::adapters::OsiAdapter::new()
            .parse_str(&document.to_string())
            .unwrap();
        let legacy_metric = legacy_graph.get_metric("adjusted_count").unwrap();
        assert_eq!(legacy_metric.r#type, sqlctx::MetricType::Derived);
        assert!(!legacy_metric.sql_is_complete);
        let legacy_result = sqlctx::SqlGenerator::new(&legacy_graph)
            .generate(&sqlctx::SemanticQuery::new().with_metrics(vec!["adjusted_count".into()]));
        if dataset_count == 1 {
            let sql = legacy_result.unwrap();
            assert!(sql.contains("COUNT(*)"), "{sql}");
            assert!(sql.contains("raw_orders0"), "{sql}");
        } else {
            assert!(legacy_result
                .unwrap_err()
                .to_string()
                .contains("metric.graph_scope.adjusted_count"));
        }
    }
}

#[test]
fn shared_ossie_fixture_manifest_matches_strict_rust_diagnostics() {
    let root = fixture_root();
    let manifest: Manifest =
        serde_yaml::from_str(&fs::read_to_string(root.join("manifest.yaml")).unwrap()).unwrap();

    for case in manifest.cases {
        let serialization = OssieSerialization::parse(&case.serialization).unwrap();
        let content = fs::read_to_string(root.join(&case.input)).unwrap();
        let status =
            OssieForwardAdapter.inspect(&content, serialization, OssieConsumerProfile::OssieCore);

        assert_eq!(status.valid, case.expected.valid, "fixture {}", case.id);
        for expected in case.expected.diagnostics {
            assert!(
                status.diagnostics.iter().any(|actual| {
                    actual.code == expected.code && actual.instance_path == expected.instance_path
                }),
                "fixture {} missing diagnostic {} at {}; actual: {:?}",
                case.id,
                expected.code,
                expected.instance_path,
                status.diagnostics
            );
        }
    }
}

fn reordered_key_document() -> serde_json::Value {
    serde_json::from_str(
        &fs::read_to_string(fixture_root().join("cases/logical-composite-key-reordered.json"))
            .unwrap(),
    )
    .unwrap()
}

#[test]
fn reordered_declared_keys_preserve_relationship_pair_order() {
    for unique_key in [false, true] {
        let mut document = reordered_key_document();
        if unique_key {
            let target = document["semantic_model"][0]["datasets"][1]
                .as_object_mut()
                .unwrap();
            let key = target.remove("primary_key").unwrap();
            target.insert("unique_keys".to_string(), serde_json::json!([key]));
        }
        let catalog = OssieForwardAdapter
            .parse_catalog(
                &document.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                OssieTarget::DuckDb,
            )
            .unwrap();
        let relationship = &catalog.scopes[0].models[0].relationships[0];
        assert_eq!(
            relationship.foreign_key_columns(),
            vec!["customer_id", "tenant_id"]
        );
        assert_eq!(relationship.primary_key_columns(), vec!["id", "tenant_id"]);
    }
}

#[test]
fn unique_key_duplicates_compare_normalized_column_sets() {
    let mut document = reordered_key_document();
    document["semantic_model"][0]["datasets"][1]["unique_keys"] =
        serde_json::json!([["ID", "TENANT_ID"]]);
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.valid, "{:?}", status.diagnostics);

    document["semantic_model"][0]["datasets"][1]["unique_keys"] =
        serde_json::json!([["ID", "TENANT_ID"], ["tenant_id", "id"]]);
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.diagnostics.iter().any(|diagnostic| {
        diagnostic.code == "ossie.semantic.dataset.key_duplicate"
            && diagnostic.instance_path == "/semantic_model/0/datasets/1/unique_keys/1"
    }));

    document["semantic_model"][0]["datasets"][1]["unique_keys"] = serde_json::json!([["id", "ID"]]);
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status
        .diagnostics
        .iter()
        .any(|diagnostic| { diagnostic.code == "ossie.semantic.dataset.key_column_duplicate" }));
}

#[test]
fn current_metadata_and_dialects_validate_without_becoming_sql_targets() {
    let content = fs::read_to_string(
        fixture_root().join("cases/logical-0.2-current-dialects-vendors/document.json"),
    )
    .unwrap();
    let status = OssieForwardAdapter.inspect(
        &content,
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.valid, "{:?}", status.diagnostics);
    let catalog = OssieForwardAdapter
        .parse_catalog(
            &content,
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
        )
        .unwrap();
    assert_eq!(
        catalog.scopes[0].models[0].dimensions[0].sql.as_deref(),
        Some("amount")
    );
    let mut non_sql: serde_json::Value = serde_json::from_str(&content).unwrap();
    non_sql["semantic_model"][0]["datasets"][0]["fields"][0]["expression"]["dialects"]
        .as_array_mut()
        .unwrap()
        .remove(0);
    let error = OssieForwardAdapter
        .parse_catalog(
            &non_sql.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
        )
        .unwrap_err();
    assert!(error
        .to_string()
        .contains("ossie.lowering.expression_unavailable"));
    for dialect in ["SIGMA", "THOUGHTSPOT"] {
        assert!(OssieTarget::parse(dialect).is_err());
    }
    let mut document: serde_json::Value = serde_json::from_str(&content).unwrap();
    document["version"] = serde_json::json!("0.1.1");
    assert!(
        !OssieForwardAdapter
            .inspect(
                &document.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
            )
            .valid
    );
    document["version"] = serde_json::json!("0.2.0.dev0");
    document["vendors"] = serde_json::json!([42]);
    assert!(
        !OssieForwardAdapter
            .inspect(
                &document.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
            )
            .valid
    );
}

const LATEST_REVISION: &str = "172a3e566f2fc9c0a733ebbb470e97c33d2bd8b1";
const OCTOBER_REVISION: &str = "b6c702ed1c07e91382a69e870c875cbd19570828";
const DRAFT_REVISION: &str = "d27a6beab519c8d3bf08ad5fc901c293205134eb";
const CONVERTER_REVISION: &str = "aaa49bc0b9aeef121d537ec2d83dcc623db1a49b";

#[test]
fn converter_revision_keeps_nonportable_expressions_distinct() {
    let mut doc = draft_document();
    let field = &mut doc["datasets"][0]["fields"][0];
    field["display_name"] = "Order amount".into();
    field["extended_metadata"] = serde_json::json!({"default_aggregation": "sum"});
    field["expression"]["nonportable_dialects"] = serde_json::json!([
        {"dialect":"OSSIE_SQL_2026", "expression":"opaque text"},
        {"dialect":"ANSI_SQL", "expression":"amount + 1"},
        {"dialect":"DUCKDB", "expression":"amount + 2"}
    ]);
    doc["datasets"][0]["metrics"][0]["display_name"] = "Total sales".into();
    let content = doc.to_string();
    for (revision, valid) in [
        (None, true),
        (Some("aaa49bc"), true),
        (Some(DRAFT_REVISION), false),
    ] {
        let status = OssieForwardAdapter.inspect_with_revision(
            &content,
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            revision,
        );
        assert_eq!(status.valid, valid, "{:?}", status.diagnostics);
        if valid {
            assert_eq!(
                status.profile.unwrap().schema_revision.as_deref(),
                Some(CONVERTER_REVISION)
            );
        }
    }
    let scope = draft_scope(&doc).unwrap();
    let amount = &scope.models[0].dimensions[0];
    assert_eq!(amount.label.as_deref(), Some("Order amount"));
    assert_eq!(
        amount.metadata.as_ref().unwrap()["ossie_display_name"],
        "Order amount"
    );
    assert_eq!(
        amount.metadata.as_ref().unwrap()["ossie_measure_only"],
        true
    );
    assert_eq!(
        amount.metadata.as_ref().unwrap()["ossie_extended_metadata"]["default_aggregation"],
        "sum"
    );
    assert_eq!(scope.metrics[0].label.as_deref(), Some("Total sales"));
    assert!(scope.metrics[0].agg.is_none());
    assert_eq!(
        scope.metrics[0].metadata.as_ref().unwrap()["ossie_display_name"],
        "Total sales"
    );
    assert!(amount.sql.as_ref().unwrap().contains("* 2"));
    doc["datasets"][0]["fields"][0]["label"] = "currency".into();
    let scope = draft_scope(&doc).unwrap();
    let amount = &scope.models[0].dimensions[0];
    assert_eq!(amount.label.as_deref(), Some("currency"));
    assert_eq!(
        amount.metadata.as_ref().unwrap()["ossie_display_name"],
        "Order amount"
    );
    for key in ["dialect", "expression"] {
        let mut invalid = doc.clone();
        invalid["datasets"][0]["fields"][0]["expression"]["nonportable_dialects"][0][key] =
            "   ".into();
        assert!(draft_scope(&invalid).is_err());
    }
    doc["datasets"][0]["fields"][0]["expression"]
        .as_object_mut()
        .unwrap()
        .remove("sql");
    for expected in ["amount + 2", "amount + 1"] {
        assert_eq!(
            draft_scope(&doc).unwrap().models[0].dimensions[0]
                .sql
                .as_deref(),
            Some(expected)
        );
        doc["datasets"][0]["fields"][0]["expression"]["nonportable_dialects"]
            .as_array_mut()
            .unwrap()
            .pop();
    }
    assert!(draft_scope(&doc).is_err());
}

#[test]
fn converter_wide_filters_and_repeated_outputs_are_revision_specific() {
    let doc = draft_document();
    let graph = draft_scope(&doc).unwrap().into_graph().unwrap();
    let generator = sqlctx::SqlGenerator::new(&graph);
    let mut query = serde_json::json!({"metrics":["orders.total",{"metric":"orders.rows","alias":"total"}],"filters":[]});
    assert!(generator.generate_ossie_wide(&query).is_ok());
    query["filters"] = serde_json::json!(["orders.amount > 1"]);
    let sql = generator.generate_ossie_wide(&query).unwrap();
    assert!(sql.contains("> 1"), "{sql}");
    assert_eq!(
        sql.replace('"', "").matches(" AS total").count(),
        2,
        "{sql}"
    );
    for filters in [
        serde_json::Value::Null,
        serde_json::json!([" "]),
        serde_json::json!("false"),
    ] {
        query["filters"] = filters;
        assert!(generator
            .generate_ossie_wide(&query)
            .unwrap_err()
            .to_string()
            .contains("E_INVALID_QUERY"));
    }
    query["filters"] = serde_json::json!(["orders.missing = 0", "true"]);
    assert!(generator
        .generate_ossie_wide(&query)
        .unwrap_err()
        .to_string()
        .contains("E_DEFERRED_MULTIPLE_FILTERS"));
    query["filters"] = serde_json::json!(["AGG(orders.amount) > 0"]);
    assert!(generator
        .generate_ossie_wide(&query)
        .unwrap_err()
        .to_string()
        .contains("E_AGGREGATE_IN_WHERE"));
    query.as_object_mut().unwrap().remove("filters");
    let old_graph = OssieForwardAdapter
        .select_scope_with_revision(
            &doc.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
            None,
            Some(DRAFT_REVISION),
        )
        .unwrap()
        .into_graph()
        .unwrap();
    let old_generator = sqlctx::SqlGenerator::new(&old_graph);
    assert!(old_generator
        .generate_ossie_wide(&query)
        .unwrap_err()
        .to_string()
        .contains("E_NAME_COLLISION"));
    let single = serde_json::json!({"metrics":["orders.total"], "filter":"orders.amount > 1"});
    assert!(generator.generate_ossie_wide(&single).is_err());
    assert!(old_generator.generate_ossie_wide(&single).is_ok());
}

#[test]
fn converter_sort_uses_qualified_positions_with_duplicate_labels() {
    let doc = serde_json::json!({
        "version":"0.3.0.dev0", "name":"sales",
        "datasets":[
            {"name":"orders","source":"order_rows","fields":[
                {"name":"account_id","expression":{"sql":"account_id"}},
                {"name":"amount","expression":{"sql":"raw * 2"}}
            ],"metrics":[{"name":"total","expression":{"sql":"SUM(amount)"}}]},
            {"name":"accounts","source":"account_rows","fields":[
                {"name":"id","expression":{"sql":"id"}},
                {"name":"account_id","expression":{"sql":"number"}}
            ]}
        ],
        "relationships":[{"name":"account","from":"orders","to":"accounts",
            "from_columns":["account_id"],"to_columns":["id"]}]
    });
    let graph = draft_scope(&doc).unwrap().into_graph().unwrap();
    let generator = sqlctx::SqlGenerator::new(&graph);
    let mut query = sqlctx::SemanticQuery::new()
        .with_dimensions(vec![
            "orders.account_id".into(),
            "accounts.account_id".into(),
        ])
        .with_metrics(vec!["orders.total".into()])
        .with_limit(1);
    for (name, order) in [
        ("orders.account_id", "1"),
        ("ACCOUNTS.ACCOUNT_ID DESC NULLS LAST", "2 DESC NULLS LAST"),
        ("orders.total DESC", "3 DESC"),
    ] {
        query.order_by = vec![name.into()];
        let sql = generator.generate(&query).unwrap();
        assert!(sql.ends_with(&format!("ORDER BY {order} LIMIT 1")), "{sql}");
    }
    for (name, code) in [
        ("account_id", "E_NAME_COLLISION"),
        ("orders.amount", "E_NAME_NOT_FOUND"),
    ] {
        query.order_by = vec![name.into()];
        assert!(generator
            .generate(&query)
            .unwrap_err()
            .to_string()
            .contains(code));
    }
    query
        .aliases
        .insert("accounts.account_id".into(), "Account number".into());
    query.order_by = vec!["Account number DESC".into()];
    assert!(generator
        .generate(&query)
        .unwrap()
        .ends_with("ORDER BY 2 DESC LIMIT 1"));
}

#[test]
fn converter_fields_bind_only_local_source_columns_and_preserve_rows() {
    let mut doc = draft_document();
    doc["datasets"][0]["source"] = "shop.order_rows".into();
    doc["datasets"][0]["fields"][0]["display_name"] = "Amount".into();
    for sql in [
        "unrelated.x",
        "source.*",
        "SUM(SUM(x)) OVER ()",
        "ROW_NUMBER() OVER (ORDER BY SUM(x))",
        "AGG(source.x)",
    ] {
        for expression in [
            serde_json::json!({"sql":sql}),
            serde_json::json!({"nonportable_dialects":[{"dialect":"DUCKDB","expression":sql}]}),
        ] {
            doc["datasets"][0]["fields"][0]["expression"] = expression;
            assert!(draft_scope(&doc).is_err(), "{sql}");
        }
    }
    for qualifier in ["source", "order_rows", "orders"] {
        let sql = format!("SUM({qualifier}.x) OVER ()");
        doc["datasets"][0]["fields"][0]["expression"] = serde_json::json!({"sql":sql});
        assert_eq!(
            draft_scope(&doc).unwrap().models[0].dimensions[0]
                .sql
                .as_deref(),
            Some("SUM(x) OVER ()")
        );
    }
}

#[test]
fn converter_calendar_fields_and_metrics_bind_for_every_portable_target() {
    let mut doc = draft_document();
    doc["datasets"][0]["fields"] = serde_json::json!([
        {"name":"placed","datatype":"DateTimeTz","expression":{"sql":"placed"}},
        {"name":"shipped","datatype":"DateTimeTz","expression":{"sql":"shipped"}},
        {"name":"weekday_number","expression":{"sql":"2 * DAYOFWEEK(placed)"}}
    ]);
    doc["datasets"][0]["metrics"] = serde_json::json!([
        {"name":"weeks","expression":{"sql":"MAX(DATEDIFF(week, placed, shipped))"}},
        {"name":"days","expression":{"sql":"MAX(DATEDIFF(day, placed, shipped))"}},
        {"name":"months","expression":{"sql":"MAX(DATEDIFF(month, placed, shipped))"}},
        {"name":"hours","expression":{"sql":"MAX(DATEDIFF(hour, placed, shipped))"}}
    ]);
    for target in [
        OssieTarget::DuckDb,
        OssieTarget::Postgres,
        OssieTarget::Snowflake,
        OssieTarget::BigQuery,
        OssieTarget::Databricks,
        OssieTarget::ClickHouse,
    ] {
        let scope = OssieForwardAdapter
            .select_scope(
                &doc.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                target,
                None,
            )
            .unwrap_or_else(|e| panic!("{target:?}: {e}"));
        let graph = scope.into_graph().unwrap();
        let query = serde_json::json!({"dimensions":["orders.weekday_number"], "metrics":["orders.weeks","orders.days","orders.months","orders.hours"]});
        let dialect = match target {
            OssieTarget::DuckDb => polyglot_sql::DialectType::DuckDB,
            OssieTarget::Postgres => polyglot_sql::DialectType::PostgreSQL,
            OssieTarget::Snowflake => polyglot_sql::DialectType::Snowflake,
            OssieTarget::BigQuery => polyglot_sql::DialectType::BigQuery,
            OssieTarget::Databricks => polyglot_sql::DialectType::Databricks,
            OssieTarget::ClickHouse => polyglot_sql::DialectType::ClickHouse,
            _ => unreachable!(),
        };
        let sql = sqlctx::SqlGenerator::new(&graph)
            .with_dialect(dialect)
            .generate_ossie_wide(&query)
            .unwrap();
        let upper = sql.to_uppercase();
        match target {
            OssieTarget::BigQuery => {
                assert!(!upper.contains("DATE_TRUNC('WEEK'"), "{sql}");
                assert!(upper.contains("WEEK(MONDAY)") && upper.contains("DATE_DIFF(CAST(P.__OSSIE_INPUT1 AS DATE), CAST(P.__OSSIE_INPUT0 AS DATE), WEEK(MONDAY))"), "{sql}");
            }
            OssieTarget::Snowflake => {
                assert!(
                    upper.contains("DATEADD(") && !upper.contains("INTERVAL ("),
                    "{sql}"
                );
            }
            OssieTarget::Databricks => assert!(
                upper.contains("MONTH(") && upper.contains("UNIX_MILLIS("),
                "{sql}"
            ),
            _ => {}
        }
        assert!(
            sql.contains("placed") && sql.contains("shipped"),
            "{target:?}: {sql}"
        );
    }
}

#[test]
fn converter_target_expressions_survive_the_duckdb_intermediate() {
    use polyglot_sql::DialectType;
    for (target, dialect, expression, expected, forbidden) in [
        (
            OssieTarget::BigQuery,
            DialectType::BigQuery,
            "MOD(EXTRACT(DAYOFWEEK FROM placed) + 5, 7) + 1",
            "EXTRACT(DAYOFWEEK",
            "%",
        ),
        (
            OssieTarget::Databricks,
            DialectType::Databricks,
            "DATE_TRUNC('week', CAST(placed AS TIMESTAMP))",
            "AS TIMESTAMP)",
            "TIMESTAMPTZ",
        ),
    ] {
        let mut doc = draft_document();
        doc["datasets"][0]["fields"][0]["expression"] = serde_json::json!({
            "nonportable_dialects": [{"dialect": target.label(), "expression": expression}]
        });
        let graph = OssieForwardAdapter
            .select_scope(
                &doc.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                target,
                None,
            )
            .unwrap()
            .into_graph()
            .unwrap();
        let sql = sqlctx::SqlGenerator::new(&graph)
            .with_dialect(dialect)
            .generate_ossie_wide(&serde_json::json!({"dimensions":["orders.amount"]}))
            .unwrap()
            .to_uppercase();
        assert!(sql.contains(expected) && !sql.contains(forbidden), "{sql}");
    }
}

#[test]
fn converter_dates_use_iso_weekdays_and_monday_boundaries() {
    let mut doc = draft_document();
    doc["datasets"][0]["source"] = "raw_orders".into();
    doc["datasets"][0]["fields"].as_array_mut().unwrap().extend([
        serde_json::json!({"name":"placed", "display_name":"Order date", "expression":{"sql":"day_value"}}),
        serde_json::json!({"name":"weekday_number", "expression":{"sql":"EXTRACT(DAYOFWEEK FROM day_value)"}}),
        serde_json::json!({"name":"weeks", "expression":{"sql":"DATEDIFF(week, day_value, DATE '2026-01-05')"}})
    ]);
    let graph = draft_scope(&doc).unwrap().into_graph().unwrap();
    let query = serde_json::json!({"dimensions":["orders.weekday_number","orders.weeks"],"filters":["DATE_PART('dayofweek', orders.placed) = 7"]});
    let sql = sqlctx::SqlGenerator::new(&graph)
        .generate_ossie_wide(&query)
        .unwrap()
        .to_uppercase();
    assert_eq!(sql.matches("ISODOW").count(), 2, "{sql}");
    assert_eq!(sql.matches("DATE_TRUNC").count(), 2, "{sql}");
    let sql = sqlctx::QueryRewriter::new(&graph).rewrite_with_dialect(
        "SELECT EXTRACT(DAYOFWEEK FROM placed) AS weekday_num, DATE_PART('dayofweek', placed) AS other_day FROM orders WHERE EXTRACT(DAYOFWEEK FROM placed) = 7",
        polyglot_sql::DialectType::DuckDB
    ).unwrap().to_uppercase();
    assert!(sql.matches("ISODOW").count() >= 3, "{sql}");
}

#[test]
fn converter_wide_paths_obey_declared_cardinality_without_assuming_unique_keys() {
    let mut doc = serde_json::json!({
        "version":"0.3.0.dev0","name":"shop","datasets":[
            {"name":"customers", "source":"raw_customers", "fields":[
                {"name":"customer_id","expression":{"sql":"customer_id"}},
                {"name":"region","expression":{"sql":"region"}}
            ], "metrics":[{"name":"customers_count","expression":{"sql":"COUNT(*)"}}]},
            {"name":"orders", "source":"raw_orders","fields":[
                {"name":"buyer","expression":{"sql":"buyer"}},
                {"name":"status","expression":{"sql":"status"}}
            ], "metrics":[{"name":"orders_count","expression":{"sql":"COUNT(*)"}}]}
        ],
        "relationships":[{"name":"customer_orders", "from":"customers", "to":"orders",
            "from_columns":["customer_id"], "to_columns":["buyer"], "cardinality":"OneToMany"}]
    });
    for (cardinality, orders_to_customer, customer_to_orders) in [
        ("OneToMany", true, false),
        ("OneToOne", true, true),
        ("ManyToOne", false, true),
    ] {
        doc["relationships"][0]["cardinality"] = cardinality.into();
        let graph = draft_scope(&doc).unwrap().into_graph().unwrap();
        for (metric, dimension, allowed) in [
            (
                "orders.orders_count",
                "customers.region",
                orders_to_customer,
            ),
            (
                "customers.customers_count",
                "orders.status",
                customer_to_orders,
            ),
        ] {
            let result = sqlctx::SqlGenerator::new(&graph).generate_ossie_wide(
                &serde_json::json!({"metrics":[metric],"dimensions":[dimension]}),
            );
            assert_eq!(
                result.is_ok(),
                allowed,
                "{cardinality} {metric}: {result:?}"
            );
            if let Ok(sql) = result {
                let sql = sql.replace('"', "");
                let condition = if metric.starts_with("orders.") {
                    "orders.buyer = customers.customer_id"
                } else {
                    "customers.customer_id = orders.buyer"
                };
                assert!(sql.contains(condition), "{sql}");
            }
        }
    }
    doc["relationships"][0]["cardinality"] = "ManyToMany".into();
    assert!(draft_scope(&doc).is_err());
    doc["relationships"][0]
        .as_object_mut()
        .unwrap()
        .remove("cardinality");
    assert_eq!(
        draft_scope(&doc).unwrap().models[0].relationships[0].r#type,
        sqlctx::RelationshipType::ManyToOne
    );
    let historical = OssieForwardAdapter.inspect_with_revision(
        &doc.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
        Some(DRAFT_REVISION),
    );
    assert!(historical
        .diagnostics
        .iter()
        .any(|d| d.code == "ossie.semantic.relationship.target_key_not_unique"));
    doc["relationships"][0]["cardinality"] = "OneToMany".into();
    let query = "metrics: [orders.orders_count]\ndimensions: [customers.region]";
    let sql = sqlctx::compile_with_yaml_query(&doc.to_string(), query).unwrap();
    assert!(sql.contains("LEFT JOIN"), "{sql}");
    let parameterized = format!("{query}\nparameter_values: {{status: paid}}");
    assert!(sqlctx::compile_with_yaml_query(&doc.to_string(), &parameterized).is_err());
}

fn draft_document() -> serde_json::Value {
    let mut document = latest_document();
    document["version"] = "0.3.0.dev0".into();
    document
}

fn draft_scope(document: &serde_json::Value) -> sqlctx::Result<sqlctx::OssieCompiledScope> {
    OssieForwardAdapter.select_scope(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
        OssieTarget::DuckDb,
        None,
    )
}

#[test]
fn draft_profile_rejects_wrapped_and_ontology_document_families() {
    let mut scope = draft_document();
    scope.as_object_mut().unwrap().remove("version");
    for document in [
        serde_json::json!({"version":"0.3.0.dev0", "semantic_model":[scope]}),
        serde_json::json!({"version":"0.3.0.dev0", "ontology":[]}),
        serde_json::json!({"version":"0.3.0.dev0", "ontology_mappings":[]}),
    ] {
        for revision in [None, Some(DRAFT_REVISION), Some(LATEST_REVISION)] {
            let status = OssieForwardAdapter.inspect_with_revision(
                &document.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                revision,
            );
            assert!(
                !status.valid && !status.executable,
                "{document}: {status:?}"
            );
            assert!(status
                .diagnostics
                .iter()
                .any(|diagnostic| diagnostic.code == "ossie.schema.profile_unsupported"));
        }
    }
}

#[test]
fn draft_profile_validates_structured_extensions_and_pinned_revision() {
    let mut document = draft_document();
    let extension = serde_json::json!([{"vendor_name":"example", "data": {
        "expression":{"sql":"AGG(opaque.not_sql)"}, "array":[null, true, 42]
    }}]);
    document["nonportable_extensions"] = extension.clone();
    document["datasets"][0]["nonportable_extensions"] = extension.clone();
    document["datasets"][0]["fields"][0]["nonportable_extensions"] = extension.clone();
    document["datasets"][0]["metrics"][0]["nonportable_extensions"] = extension;
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.valid, "{:?}", status.diagnostics);
    assert_eq!(
        status.profile.unwrap().schema_revision.as_deref(),
        Some(CONVERTER_REVISION)
    );
    let scope = draft_scope(&document).unwrap();
    assert_eq!(
        scope.models[0].metadata.as_ref().unwrap()["ossie_nonportable_extensions"],
        document["datasets"][0]["nonportable_extensions"]
    );
    assert_eq!(
        scope.models[0].metadata.as_ref().unwrap()["ossie_scope_nonportable_extensions"],
        document["nonportable_extensions"]
    );
    assert_eq!(
        scope.metrics[0].metadata.as_ref().unwrap()["ossie_nonportable_extensions"],
        document["datasets"][0]["metrics"][0]["nonportable_extensions"]
    );
    assert!(OssieForwardAdapter
        .select_scope_with_revision(
            &document.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
            None,
            Some("d27a6be")
        )
        .is_ok());
    assert!(OssieForwardAdapter
        .select_scope_with_revision(
            &document.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
            None,
            Some(LATEST_REVISION)
        )
        .is_err());
    document["nonportable_extensions"][0]["data"] = "{}".into();
    assert!(draft_scope(&document).is_err());
    document
        .as_object_mut()
        .unwrap()
        .remove("nonportable_extensions");
    document["custom_extensions"] = serde_json::json!([]);
    assert!(draft_scope(&document).is_err());
}

#[test]
fn converter_agg_checks_the_selected_measure_and_keeps_its_home() {
    let mut document = draft_document();
    let selected = |sql: &str| serde_json::json!({"nonportable_dialects":[{"dialect":"DUCKDB","expression":sql}]});
    let composed =
        serde_json::json!([{"name":"composed","expression":selected("AGG(orders.total)")}]);
    for invalid in [
        "1",
        "SUM(amount) + amount",
        "SUM(SUM(amount))",
        "SUM(amount) OVER ()",
    ] {
        document["datasets"][0]["metrics"][0]["expression"]["sql"] = invalid.into();
        document["metrics"] = composed.clone();
        assert!(
            draft_scope(&document)
                .unwrap_err()
                .to_string()
                .contains("valid aggregate measure"),
            "{invalid}"
        );
        document.as_object_mut().unwrap().remove("metrics");
        let graph = draft_scope(&document).unwrap().into_graph().unwrap();
        let result = sqlctx::QueryRewriter::new(&graph).rewrite_with_dialect(
            "SELECT AGG(total) FROM orders",
            polyglot_sql::DialectType::DuckDB,
        );
        assert!(
            result
                .unwrap_err()
                .to_string()
                .contains("valid aggregate measure"),
            "{invalid}"
        );
    }
    document["metrics"] = composed;
    for sql in [
        "COUNT(1)",
        "COUNT(DISTINCT 1)",
        "SUM(1)",
        "SUM(1) FILTER (WHERE amount > 0)",
    ] {
        document["datasets"][0]["metrics"][0]["expression"]["sql"] = sql.into();
        let graph = draft_scope(&document).unwrap().into_graph().unwrap();
        let output = sqlctx::SqlGenerator::new(&graph)
            .generate_ossie_wide(&serde_json::json!({"metrics":["composed"]}))
            .unwrap_or_else(|e| panic!("{sql}: {e}"));
        assert!(
            output.contains("__ossie_row") && !output.contains("AGG("),
            "{output}"
        );
    }
    for invalid in [
        "AGG(orders.amount)",
        "AGG(orders.total) FILTER (WHERE TRUE)",
        "AGG(orders.total) OVER ()",
        "AGG(orders.total) + __ossie_composed_0",
        "vendor.AGG(orders.total)",
    ] {
        document["metrics"][0]["expression"] = selected(invalid);
        assert!(draft_scope(&document).is_err(), "{invalid}");
    }
    document.as_object_mut().unwrap().remove("metrics");
    document["datasets"][0]["metrics"][0]["expression"] = selected("AGG(source.total)");
    assert!(draft_scope(&document)
        .unwrap_err()
        .to_string()
        .contains("source measure-relation metadata"));
}

#[test]
fn converter_default_changes_only_for_legacy_expression_syntax() {
    let mut doc = draft_document();
    let revision = |doc: &serde_json::Value| {
        OssieForwardAdapter
            .inspect(
                &doc.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
            )
            .profile
            .unwrap()
            .schema_revision
            .unwrap()
    };
    assert_eq!(revision(&doc), CONVERTER_REVISION);
    doc["datasets"][0]["fields"][0]["expression"] = serde_json::json!({
        "dialects": [{"dialect": "DUCKDB", "expression": "amount * 2"}]
    });
    assert_eq!(revision(&doc), DRAFT_REVISION);
    assert!(draft_scope(&doc).is_ok());
}

#[test]
fn draft_model_agg_composes_dataset_metrics_and_keeps_their_inputs() {
    let mut document = draft_document();
    document["metrics"] = serde_json::json!([
        {"name":"average", "expression":{"sql":"AGG(orders.total) / AGG(orders.rows)"}},
        {"name":"physical_total", "expression":{"sql":"AGG(orders.physical)"}}
    ]);
    let scope = draft_scope(&document).unwrap();
    let graph = scope.into_graph().unwrap();
    let sql = sqlctx::SqlGenerator::new(&graph)
        .generate(
            &sqlctx::SemanticQuery::new()
                .with_metrics(vec!["average".into(), "physical_total".into()]),
        )
        .unwrap();
    assert!(sql.contains("amount * 2"), "{sql}");
    assert!(!sql.contains("AGG("), "{sql}");
    assert!(!sql.contains("source.amount"), "{sql}");
    assert_eq!(graph.metric_owner("orders.rows"), Some("orders"));
}

#[test]
fn draft_agg_rejects_invalid_references_and_unsupported_source_measures() {
    for expression in [
        "AGG(orders.amount)",
        "AGG(orders.missing)",
        "AGG(total)",
        "AGG(orders.total + 1)",
        "AGG(orders.total, orders.rows)",
        "AGG(orders.total) FILTER (WHERE orders.amount > 0)",
        "orders.total",
        "SUM(orders.total)",
    ] {
        let mut document = draft_document();
        document["metrics"] = serde_json::json!([{"name":"bad", "expression":{"sql":expression}}]);
        assert!(draft_scope(&document).is_err(), "{expression}");
    }
    let mut document = draft_document();
    document["datasets"][0]["fields"][0]["expression"]["sql"] = "AGG(amount)".into();
    assert!(draft_scope(&document).is_err());
    let mut document = draft_document();
    document["datasets"][0]["metrics"][0]["expression"]["sql"] = "AGG(source.total)".into();
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.valid, "{:?}", status.diagnostics);
    assert!(draft_scope(&document)
        .unwrap_err()
        .to_string()
        .contains("source measure-relation metadata"));
}

#[test]
fn draft_composition_keeps_quoted_and_regular_metric_names_distinct() {
    let mut document = draft_document();
    document["datasets"][0]["metrics"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({
            "name":"\"total\"", "expression":{"sql":"SUM(source.amount)"}
        }));
    document["metrics"] = serde_json::json!([
        {"name":"regular", "expression":{"sql":"AGG(orders.total)"}},
        {"name":"quoted", "expression":{"sql":"AGG(orders.\"total\")"}}
    ]);
    let scope = draft_scope(&document).unwrap();
    assert_eq!(scope.metrics[4].sql, scope.metrics[0].sql);
    assert_eq!(scope.metrics[5].sql, scope.metrics[3].sql);
    assert_ne!(scope.metrics[4].sql, scope.metrics[5].sql);
}

#[test]
fn draft_keys_require_unique_items_in_the_pinned_schema() {
    let mut document = draft_document();
    document["datasets"][0]["primary_key"] = serde_json::json!(["amount", "amount"]);
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status
        .diagnostics
        .iter()
        .any(|diagnostic| diagnostic.code == "ossie.schema.unique_items"
            && diagnostic.instance_path == "/datasets/0/primary_key"));
}

#[test]
fn earlier_draft_tpcds_file_imports_without_source_edits() {
    let content = fs::read_to_string(
        fixture_root().join("upstream/d27a6be/examples/tpcds_semantic_model.yaml"),
    )
    .unwrap();
    let scope = OssieForwardAdapter
        .select_scope_with_revision(
            &content,
            OssieSerialization::Yaml,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
            None,
            Some(DRAFT_REVISION),
        )
        .unwrap();
    assert_eq!(scope.scope_id, "tpcds_retail_model");
    assert_eq!(
        scope.models[0].table.as_deref(),
        Some("tpcds.public.store_sales")
    );
    assert_eq!(
        scope.models[0].metadata.as_ref().unwrap()["ossie_schema_revision"],
        DRAFT_REVISION
    );
    let graph = scope.into_graph().unwrap();
    let sql = sqlctx::SqlGenerator::new(&graph)
        .generate(&sqlctx::SemanticQuery::new().with_metrics(vec!["total_sales".into()]))
        .unwrap();
    assert!(sql.contains("store_sales"), "{sql}");
}

fn latest_document() -> serde_json::Value {
    serde_json::json!({"version": "0.2.0.dev0", "name": "commerce", "datasets": [{
        "name": "orders", "source": "orders", "fields": [
            {"name": "amount", "expression": {"sql": "amount * 2"}}
        ], "metrics": [
            {"name": "total", "expression": {"sql": "SUM(amount)"}},
            {"name": "physical", "expression": {"sql": "SUM(source.amount)"}},
            {"name": "rows", "expression": {"sql": "COUNT(*)"}}
        ]
    }]})
}

fn latest_scope(document: &serde_json::Value) -> sqlctx::Result<sqlctx::OssieCompiledScope> {
    OssieForwardAdapter.select_scope_with_revision(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
        OssieTarget::DuckDb,
        None,
        Some(LATEST_REVISION),
    )
}

#[test]
fn latest_features_infer_an_immutable_revision_and_preserve_historical_selection() {
    let document = latest_document();
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status.valid, "{:?}", status.diagnostics);
    assert_eq!(
        status.profile.unwrap().schema_revision.as_deref(),
        Some(LATEST_REVISION)
    );
    let historical = OssieForwardAdapter.inspect_with_revision(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
        Some(OCTOBER_REVISION),
    );
    assert!(!historical.valid);
    assert!(historical
        .diagnostics
        .iter()
        .any(|diagnostic| diagnostic.code == "ossie.schema.additional_properties"));
    let ambiguous = serde_json::json!({"version":"0.2.0.dev0", "name":"old", "datasets":[{"name":"t", "source":"t"}]});
    let inferred = OssieForwardAdapter.inspect(
        &ambiguous.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert_eq!(
        inferred.profile.unwrap().schema_revision.as_deref(),
        Some(OCTOBER_REVISION)
    );
    assert!(OssieForwardAdapter
        .inspect_with_revision(
            &ambiguous.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            Some("unknown")
        )
        .diagnostics
        .iter()
        .any(|diagnostic| diagnostic.code == "ossie.schema.profile_unsupported"));
}

#[test]
fn latest_sql_is_authoritative_portable_form_with_exact_target_precedence() {
    let mut document = latest_document();
    document["datasets"][0]["fields"][0]["expression"] = serde_json::json!({
        "sql":"amount * 2", "dialects":[
            {"dialect":"OSSIE_SQL_2026", "expression":"amount * 999"},
            {"dialect":"UNREGISTERED_VENDOR", "expression":"opaque text"},
            {"dialect":"SNOWFLAKE", "expression":"amount * 3"}
        ]
    });
    let scope = latest_scope(&document).unwrap();
    assert_eq!(
        scope.models[0].dimensions[0].sql.as_deref(),
        Some("amount * 2")
    );
    let scope = OssieForwardAdapter
        .select_scope(
            &document.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::Snowflake,
            None,
        )
        .unwrap();
    assert_eq!(
        scope.models[0].dimensions[0].sql.as_deref(),
        Some("amount * 3")
    );
    document["datasets"][0]["fields"][0]["expression"] = serde_json::json!({"dialects":[{"dialect":"UNREGISTERED_VENDOR", "expression":"opaque text"}]});
    assert!(latest_scope(&document).is_err());
}

#[test]
fn latest_dataset_metrics_bind_fields_source_columns_and_row_counts_separately() {
    let scope = latest_scope(&latest_document()).unwrap();
    assert_eq!(
        scope.models[0].metadata.as_ref().unwrap()["ossie_scope_name"],
        "commerce"
    );
    assert_eq!(
        scope
            .metrics
            .iter()
            .map(|metric| metric.name.as_str())
            .collect::<Vec<_>>(),
        vec!["orders.total", "orders.physical", "orders.rows"]
    );
    assert_eq!(scope.metrics[0].sql.as_deref(), Some("SUM(orders.amount)"));
    let graph = scope.into_graph().unwrap();
    assert_eq!(graph.metric_owner("orders.rows"), Some("orders"));
    let sql = sqlctx::SqlGenerator::new(&graph)
        .generate(&sqlctx::SemanticQuery::new().with_metrics(vec![
            "orders.total".into(),
            "orders.physical".into(),
            "orders.rows".into(),
        ]))
        .unwrap();
    assert!(sql.contains("amount * 2"), "{sql}");
    assert!(sql.contains("amount AS"), "{sql}");
    assert!(sql.contains("1 AS"), "{sql}");
    assert!(!sql.contains("source.amount"), "{sql}");
}

#[test]
fn clickhouse_count_star_preserves_the_declaring_dataset_qualifier() {
    // ClickHouse quotes a dotted column name as a single identifier. The
    // synthetic row input must stay qualified through serialization and reparse.
    let scope = OssieForwardAdapter
        .select_scope_with_revision(
            &latest_document().to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::ClickHouse,
            None,
            Some(LATEST_REVISION),
        )
        .unwrap();
    let graph = scope.into_graph().unwrap();
    assert_eq!(graph.metric_owner("orders.rows"), Some("orders"));
}

#[test]
fn latest_metric_namespaces_reject_undeclared_cross_dataset_and_metric_references() {
    for sql in [
        "SUM(missing)",
        "SUM(orders.amount)",
        "SUM(other.amount)",
        "total * 2",
    ] {
        let mut document = latest_document();
        document["datasets"][0]["metrics"][0]["expression"] = serde_json::json!({"sql": sql});
        assert!(latest_scope(&document).is_err(), "dataset metric {sql}");
    }
    for sql in [
        "SUM(amount)",
        "SUM(orders.missing)",
        "SUM(orders.total)",
        "global * 2",
    ] {
        let mut document = latest_document();
        document["metrics"] = serde_json::json!([{"name":"global", "expression":{"sql":sql}}]);
        assert!(latest_scope(&document).is_err(), "model metric {sql}");
    }
    let mut document = latest_document();
    document["metrics"] =
        serde_json::json!([{"name":"global", "expression":{"sql":"SUM(orders.amount)"}}]);
    assert!(latest_scope(&document).is_ok());
}

#[test]
fn latest_dataset_field_metric_collisions_and_source_shadowing_fail_closed() {
    let mut document = latest_document();
    document["datasets"][0]["metrics"][0]["name"] = serde_json::json!("AMOUNT");
    let status = OssieForwardAdapter.inspect(
        &document.to_string(),
        OssieSerialization::Json,
        OssieConsumerProfile::OssieCore,
    );
    assert!(status
        .diagnostics
        .iter()
        .any(|diagnostic| diagnostic.code == "ossie.semantic.metric.field_name_collision"));
    let mut document = latest_document();
    document["datasets"][0]["fields"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"name":"source", "expression":{"sql":"amount"}}));
    assert!(latest_scope(&document)
        .unwrap_err()
        .to_string()
        .contains("shadows"));
}

#[test]
fn portable_window_order_is_explicit_in_final_duckdb_sql() {
    for (ordering, placement) in [
        ("ASC", "ASC NULLS LAST"),
        ("DESC", "DESC NULLS FIRST"),
        ("ASC NULLS FIRST", "ASC NULLS FIRST"),
        ("DESC NULLS LAST", "DESC NULLS LAST"),
    ] {
        let document = serde_json::json!({"version":"0.2.0.dev0", "name":"window", "datasets":[{
            "name":"orders", "source":"orders", "fields":[
                {"name":"amount", "expression":{"sql":"amount"}},
                {"name":"position", "expression":{"sql":format!("ROW_NUMBER() OVER (ORDER BY amount {ordering})")}}
            ]
        }]});
        let graph = latest_scope(&document).unwrap().into_graph().unwrap();
        let sql = sqlctx::SqlGenerator::new(&graph)
            .generate(
                &sqlctx::SemanticQuery::new()
                    .with_dimensions(vec!["orders.amount".into(), "orders.position".into()]),
            )
            .unwrap();
        assert!(sql.contains(&format!("amount {placement}")), "{sql}");
    }
}

#[test]
fn latest_official_scott_model_compiles_with_declared_dataset_owners() {
    let path = fixture_root().join("latest-query-172a3e5/scott/scott_model.ossie.yaml");
    let content = fs::read_to_string(path).unwrap();
    let catalog = OssieForwardAdapter
        .parse_catalog(
            &content,
            OssieSerialization::Yaml,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
        )
        .unwrap();
    assert_eq!(
        catalog.profile.schema_revision.as_deref(),
        Some(LATEST_REVISION)
    );
    let graph = catalog
        .scopes
        .into_iter()
        .next()
        .unwrap()
        .into_graph()
        .unwrap();
    assert_eq!(graph.metric_owner("emp.sum_sal"), Some("emp"));
    assert_eq!(graph.metric_owner("dept.dept_count"), Some("dept"));
    let sql = sqlctx::SqlGenerator::new(&graph)
        .generate(
            &sqlctx::SemanticQuery::new()
                .with_metrics(vec!["emp.sum_sal".into(), "emp.emp_count".into()]),
        )
        .unwrap();
    assert!(sql.contains("FROM scott.emp"), "{sql}");
    assert!(sql.contains("SUM("), "{sql}");
    assert!(sql.contains("COUNT("), "{sql}");
}

#[test]
fn latest_filter_predicates_do_not_cross_dataset_populations() {
    let mut document = latest_document();
    document["datasets"].as_array_mut().unwrap().push(serde_json::json!({
        "name":"returns", "source":"returns", "fields":[{"name":"amount", "expression":{"sql":"amount"}}]
    }));
    for expression in [
        "SUM(orders.amount) FILTER (WHERE returns.amount > 0)",
        "ROUND(orders.amount) FILTER (WHERE orders.amount > 0)",
    ] {
        document["metrics"] = serde_json::json!([{"name":"bad", "expression":{"sql":expression}}]);
        assert!(latest_scope(&document).is_err(), "{expression}");
    }
    document["metrics"] = serde_json::json!([{"name":"good", "expression":{"sql":"SUM(orders.amount) FILTER (WHERE orders.amount > 0)"}}]);
    assert!(latest_scope(&document).is_ok());
}

#[test]
fn latest_scope_identity_is_opaque_and_model_aggregate_grain_is_query_time() {
    let mut document = latest_document();
    document["name"] = serde_json::json!("Sales semantic model");
    assert_eq!(
        latest_scope(&document).unwrap().scope_id,
        "Sales semantic model"
    );
    for expression in [
        "COUNT(*)",
        "SUM(1)",
        "COUNT(*) FILTER (WHERE orders.amount > 0)",
    ] {
        document["metrics"] =
            serde_json::json!([{"name":"ambiguous", "expression":{"sql":expression}}]);
        let graph = latest_scope(&document).unwrap().into_graph().unwrap();
        let result = sqlctx::SqlGenerator::new(&graph)
            .generate_ossie_wide(&serde_json::json!({"metrics":["ambiguous"]}));
        assert!(
            result
                .unwrap_err()
                .to_string()
                .contains("E_AMBIGUOUS_MEASURE_GRAIN"),
            "{expression}"
        );
    }
}

#[test]
fn latest_portable_agg_is_reserved_without_reinterpreting_historical_or_vendor_sql() {
    let mut document = latest_document();
    for function in ["AGG", "agg", "Agg"] {
        document["datasets"][0]["fields"][0]["expression"] =
            serde_json::json!({"sql":format!("{function}(amount)")});
        assert!(latest_scope(&document)
            .unwrap_err()
            .to_string()
            .contains("reserved"));
    }
    document["datasets"][0]["fields"][0]["expression"] = serde_json::json!({"sql":"amount", "dialects":[{"dialect":"OSSIE_SQL_2026", "expression":"AGG(amount)"}]});
    assert!(
        latest_scope(&document).is_ok(),
        "authoritative sql overrides the older portable variant"
    );
    document["datasets"][0]["fields"][0]["expression"] =
        serde_json::json!({"dialects":[{"dialect":"ANSI_SQL", "expression":"AGG(amount)"}]});
    assert!(
        latest_scope(&document).is_ok(),
        "vendor expressions retain their meaning"
    );
    document["datasets"][0]
        .as_object_mut()
        .unwrap()
        .remove("metrics");
    document["datasets"][0]["fields"][0]["expression"] =
        serde_json::json!({"dialects":[{"dialect":"OSSIE_SQL_2026", "expression":"AGG(amount)"}]});
    assert!(OssieForwardAdapter
        .select_scope_with_revision(
            &document.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
            OssieTarget::DuckDb,
            None,
            Some(OCTOBER_REVISION)
        )
        .is_ok());
}

#[test]
fn dataset_count_star_filter_binds_its_predicate_before_runtime_handoff() {
    let mut document = latest_document();
    document["datasets"][0]["metrics"][2]["expression"] =
        serde_json::json!({"sql":"COUNT(*) FILTER (WHERE amount > 10)"});
    let scope = latest_scope(&document).unwrap();
    assert!(scope.metrics[2]
        .sql
        .as_ref()
        .unwrap()
        .contains("orders.amount > 10"));
    assert!(scope.into_graph().is_ok());
    document["datasets"][0]["metrics"][2]["expression"] =
        serde_json::json!({"sql":"COUNT(*) FILTER (WHERE missing > 10)"});
    assert!(latest_scope(&document).is_err());
}
