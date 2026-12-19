from scripts.benchmark_semantic_sql_planner import run_benchmarks


def test_semantic_engine_comparison():
    import pytest

    pytest.importorskip("sqlctx_rs")
    pytest.importorskip("resource")
    from scripts.benchmark_semantic_engines import run_benchmarks as compare_engines

    results = compare_engines(rows=1000, iterations=2)["engines"]
    for name in ("python", "rust"):
        result = results[name]
        assert result["compile_peak_mib"] >= result["layer_peak_mib"] >= result["baseline_mib"] > 0
        # Each worker starts fresh. No structured case needs both compilers.
        assert result["sqlglot_loaded"] is (name == "python")
        # The policy workload renders a real row filter. Only the Python
        # compiler should need to initialize Jinja to do that.
        assert result["jinja2_loaded"] is (name == "python")
        plans = result["plans"]
        assert set(plans) == {"grouped", "joined", "fanout", "cumulative", "policy", "rollup"}
        for plan in plans.values():
            assert plan["rows_returned"] > 0
            assert plan["p95_ms"] >= plan["median_ms"] > 0
            assert plan["varying_limit"]["p95_ms"] >= plan["varying_limit"]["median_ms"] > 0
            assert plan["execution"]["p95_ms"] >= plan["execution"]["median_ms"] > 0


def test_semantic_sql_planner_benchmark_proof_fields():
    results = run_benchmarks(row_count=10_000, iterations=1)

    assert results
    assert {result["name"] for result in results} >= {
        "wrapped_preaggregation",
        "aggregate_boundary_sum_rollup_preagg",
        "window_inner_preaggregation",
        "fanout_child_preaggregation",
        "linear_cte_chain_preaggregation",
        "multi_semantic_cte_island_preaggregation",
        "dimension_distinct_wrapper",
        "dimension_slicer_null_search_limit",
        "global_row_number_topn",
        "topn_pagination_preaggregation",
        "additive_total_union_preaggregation",
        "virtual_dataset_time_rls_source_fallback",
        "conditional_pivot_preaggregation",
        "time_expression_grain_rollup_preaggregation",
        "union_branch_semantic_islands_preaggregation",
        "projection_width_reduction_wide_key",
    }

    for result in results:
        assert result["rows_equal"] is True
        assert result["chosen_plan_matches"] is not False
        assert result["expected_rules_present"] is True
        assert result["expected_fragments_present"] is not False
        assert result["forbidden_fragments_absent"] is not False
        assert isinstance(result["sql_changed"], bool)
        assert result["baseline_ms"] >= 0
        assert result["optimized_ms"] >= 0

    performance_cases = [result for result in results if result["case_type"] == "performance"]
    assert performance_cases
    assert all(result["min_speedup"] is not None for result in performance_cases)
    assert all("speedup_floor_met" in result for result in performance_cases)
