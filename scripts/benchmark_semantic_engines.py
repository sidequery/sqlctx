"""Run with uv run python -m scripts.benchmark_semantic_engines and a release sqlctx_rs."""

from __future__ import annotations

import argparse
import json
import math
import platform
import re
import resource
import statistics
import subprocess
import sys
import time
from collections import Counter

import duckdb

from scripts.benchmark_semantic_sql_planner import _build_layer, _load_tables
from sqlctx import SecurityPolicy

ENGINES = ("python", "rust")
LIMIT = re.compile(r"\bLIMIT\s+(\d+)\b", re.IGNORECASE)
CASES = {
    "grouped": {"dimensions": ["orders.status"]},
    "joined": {"dimensions": ["customers.region", "orders.status"], "filters": ["customers.tier = 'premium'"]},
    "fanout": {"metrics": ["orders.revenue", "customers.count"], "dimensions": ["customers.region"]},
    "cumulative": {"metrics": ["running_total_revenue"], "dimensions": ["orders.order_date__month"]},
    "rollup": {"dimensions": ["orders.status"], "use_preaggregations": True},
    "policy": {"dimensions": ["orders.status"], "user_attributes": {"max_id": 500}},
}


def _peak_mib():
    # ru_maxrss includes native allocations. Use a fresh process for each
    # compiler so neither the other extension nor the dataset sets the peak.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)


def _summary(ns):
    return {
        "median_ms": round(statistics.median(ns) / 1e6, 4),
        "p95_ms": round(sorted(ns)[math.ceil(0.95 * len(ns)) - 1] / 1e6, 4),
    }


def _compile(engine, iterations):
    baseline = _peak_mib()
    layer = _build_layer(None, engine=engine)
    layer_peak = _peak_mib()
    plans = {}
    try:
        for name, options in CASES.items():
            if name == "policy":
                layer.graph.models["orders"].security = SecurityPolicy(row_filters=["customer_id <= {{ user.max_id }}"])
            query = {"metrics": ["orders.revenue"], "use_preaggregations": False, **options}
            samples = []
            for _ in range(iterations + 1):
                start = time.perf_counter_ns()
                sql = layer.compile(**query)
                samples.append(time.perf_counter_ns() - start)
                if layer.last_engine_selection != {"engine": engine, "reason": None}:
                    raise RuntimeError(f"{name}: unexpected engine selection {layer.last_engine_selection}")
            if ("orders_preagg_by_status" in sql.lower()) != (name == "rollup"):
                raise RuntimeError(f"{engine}/{name}: unexpected rollup routing")
            plans[name] = {"sql": sql, "first_ms": round(samples[0] / 1e6, 4), **_summary(samples[1:])}
            # A different request on every call distinguishes graph reuse
            # from replaying the SQL of the immediately preceding request.
            varied = []
            for limit in range(100, 100 + iterations):
                request = {**query, "limit": limit}
                start = time.perf_counter_ns()
                paginated = layer.compile(**request)
                varied.append(time.perf_counter_ns() - start)
                if layer.last_engine_selection != {"engine": engine, "reason": None}:
                    raise RuntimeError(f"{name}: unexpected engine selection {layer.last_engine_selection}")
                if ("orders_preagg_by_status" in paginated.lower()) != (name == "rollup"):
                    raise RuntimeError(f"{engine}/{name}: unexpected paginated rollup routing")
                if str(limit) not in LIMIT.findall(paginated):
                    raise RuntimeError(f"{engine}/{name}: requested limit {limit} missing from SQL")
            plans[name]["varying_limit"] = _summary(varied)
        return {
            "baseline_mib": round(baseline, 2),
            "layer_peak_mib": round(layer_peak, 2),
            "compile_peak_mib": round(_peak_mib(), 2),
            "sqlglot_loaded": "sqlglot" in sys.modules,
            "jinja2_loaded": "jinja2" in sys.modules,
            "plans": plans,
        }
    finally:
        layer.adapter.close()


def run_benchmarks(rows: int, iterations: int) -> dict:
    if rows < 5 or iterations < 1:
        raise ValueError("Use at least five rows and one iteration")
    results = {
        engine: json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "scripts.benchmark_semantic_engines",
                    "--worker",
                    engine,
                    "--iterations",
                    str(iterations),
                ]
            )
        )
        for engine in ENGINES
    }
    layer = _build_layer(None, engine="python")
    try:
        layer.conn.execute("set threads = 1")
        layer.conn.execute("set temp_directory = ''")
        _load_tables(layer, rows)
        for name in CASES:
            plans = {engine: results[engine]["plans"][name] for engine in ENGINES}
            statements = {engine: plan.pop("sql") for engine, plan in plans.items()}
            samples = {engine: [] for engine in ENGINES}
            # Warm both statements and verify their complete multisets, including
            # multiplicity and nulls. Alternate which engine's SQL runs first.
            for index in range(iterations + 1):
                for engine in ENGINES if index % 2 == 0 else reversed(ENGINES):
                    start = time.perf_counter_ns()
                    cursor = layer.conn.execute(statements[engine])
                    data = cursor.fetchall()
                    elapsed = time.perf_counter_ns() - start
                    if index:
                        samples[engine].append(elapsed)
                    else:
                        if not data:
                            raise RuntimeError(f"{name}: empty benchmark result")
                        result = ([column[0] for column in cursor.description], Counter(data))
                        if engine == "python":
                            reference = result
                        elif result != reference:
                            raise RuntimeError(f"{name}: Python and Rust results differ: {reference} vs {result}")
                        plans[engine]["rows_returned"] = len(data)
            for engine, plan in plans.items():
                plan["execution"] = _summary(samples[engine])
    finally:
        layer.adapter.close()
    return {
        "rows": rows,
        "iterations": iterations,
        "python": platform.python_version(),
        "duckdb": duckdb.__version__,
        "machine": platform.machine(),
        "engines": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--iterations", type=int, default=50)
    parser.add_argument(
        "--require-faster", action="store_true", help="Require lower Rust medians for both compile runs"
    )
    parser.add_argument(
        "--require-lower-peak", action="store_true", help="Require lower Rust peak RSS in fresh compiler processes"
    )
    parser.add_argument("--worker", choices=ENGINES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    report = _compile(args.worker, args.iterations) if args.worker else run_benchmarks(args.rows, args.iterations)
    print(json.dumps(report, indent=2))
    if args.require_lower_peak and not args.worker:
        python_peak, rust_peak = (report["engines"][engine]["compile_peak_mib"] for engine in ENGINES)
        if rust_peak >= python_peak:
            sys.exit(f"Rust peak RSS ({rust_peak} MiB) did not beat Python ({python_peak} MiB)")
    if args.require_faster and not args.worker:
        slower = []
        for name in CASES:
            python, rust = (report["engines"][engine]["plans"][name] for engine in ENGINES)
            if rust["median_ms"] >= python["median_ms"]:
                slower.append(name)
            if rust["varying_limit"]["median_ms"] >= python["varying_limit"]["median_ms"]:
                slower.append(f"{name} (varying limit)")
        if slower:
            sys.exit("Rust compilation missed the Python median for " + ", ".join(slower))
