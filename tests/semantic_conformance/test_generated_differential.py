"""Seeded differential campaigns and replay of minimized JSON fixtures.

Configuration is environment-scoped to this module; no global pytest options
or engine defaults are changed. See differential/README.md for volume runs.
"""

import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from time import perf_counter

import pytest

from tests.semantic_conformance.differential.generator import (
    CAMPAIGN_CYCLE,
    INTERACTION_FAMILIES,
    JOIN_FAMILIES,
    JOIN_METRICS,
    REFERENCE_FAMILIES,
    generate_case,
    generate_interaction_case,
    generate_reference_case,
    join_witness,
    population_cases,
    selected_join_metrics,
    witnessed_join_metrics,
)
from tests.semantic_conformance.differential.harness import Case, DifferentialRunner, outcome_dict, runtime_provenance
from tests.semantic_conformance.differential.minimize import minimize


def positive_env(name, default, *, allow_zero=False):
    value = int(os.environ.get(name, default))
    if value < (0 if allow_zero else 1):
        raise ValueError(f"{name} must be {'nonnegative' if allow_zero else 'positive'}")
    return value


def check_coverage(report, minimum_cycles):
    count = report["requested_model_query_cases"]
    assert report["checked"] == report["requested"]
    assert count >= minimum_cycles * CAMPAIGN_CYCLE
    if count < CAMPAIGN_CYCLE:
        return
    for family in JOIN_FAMILIES:
        for metric in JOIN_METRICS:
            pair = f"{family}:{metric}"
            assert report["join_metric_inputs"].get(pair, 0) >= count // CAMPAIGN_CYCLE, f"Missing inputs for {pair}"
            if minimum_cycles:
                assert report["nonempty_join_metric_populations"].get(pair, 0), f"Only empty results for {pair}"
    if minimum_cycles:
        for shape in ("direct", "cte"):
            assert report["rewrite_inputs"].get(shape, 0), f"No {shape} SQL rewrites"
        for family in (*REFERENCE_FAMILIES, *INTERACTION_FAMILIES):
            assert report["reference_inputs"].get(family, 0) >= minimum_cycles, f"Missing reference inputs for {family}"
            assert report["nonempty_reference_populations"].get(family, 0), f"Only empty results for {family}"


def write_ci_summary(report):
    if not (path := os.environ.get("GITHUB_STEP_SUMMARY")):
        return
    with Path(path).open("a") as summary:
        print("### Semantic compiler parity", file=summary)
        print(f"Seed `{report['seed']}`, start `{report['start']}`", file=summary)
        print(
            f"\n{report['unique_compiler_inputs']} distinct compiler inputs, "
            f"{report['passed']}/{report['requested']} populations passed, "
            f"{report['successful_executions'].get('rust_rewrite', 0)} native SQL rewrites executed.",
            file=summary,
        )
        print("\nSeeded populations with matched keys and a non-null selected metric\n", file=summary)
        print("| Join | " + " | ".join(JOIN_METRICS) + " |", file=summary)
        print("|---|" + "---:|" * len(JOIN_METRICS), file=summary)
        for family in JOIN_FAMILIES:
            counts = report["witnessed_join_metric_populations"]
            cells = [str(counts.get(f"{family}:{metric}", 0)) for metric in JOIN_METRICS]
            print(f"| {family} | " + " | ".join(cells) + " |", file=summary)
        print("\n| Independent reference | Inputs | Nonempty populations |\n|---|---:|---:|", file=summary)
        for family, inputs in sorted(report["reference_inputs"].items()):
            nonempty = report["nonempty_reference_populations"].get(family, 0)
            print(f"| {family} | {inputs} | {nonempty} |", file=summary)


@pytest.fixture
def runner():
    if os.environ.get("SQLCTX_DIFFERENTIAL_REQUIRE_RUST", "0") == "1":
        __import__("sqlctx_rs")
    else:
        pytest.importorskip("sqlctx_rs", reason="Differential execution requires the real Rust extension")
    instance = DifferentialRunner()
    yield instance
    instance.close()


@pytest.mark.parametrize("family", JOIN_FAMILIES)
@pytest.mark.parametrize("metric", JOIN_METRICS)
def test_matched_join_metric(runner, family, metric):
    # Sparse, filtered and unmatched populations are intentional in the rotating
    # campaign. Guarantee each pair also has a known, non-NULL physical answer.
    case = join_witness(family, metric)
    outcome = runner.evaluate(case)
    assert outcome.failure_class is None, json.dumps(outcome_dict(outcome), indent=2)
    assert witnessed_join_metrics(case, outcome.reference.columns, outcome.reference.rows) == {f"{family}:{metric}"}


def test_seeded_differential_campaign(runner, tmp_path, record_property):
    seed = int(os.environ.get("SQLCTX_DIFFERENTIAL_SEED", "20261005"))
    count = positive_env("SQLCTX_DIFFERENTIAL_CASES", CAMPAIGN_CYCLE)
    variants = positive_env("SQLCTX_DIFFERENTIAL_DATA_VARIANTS", "1")
    minimum_cycles = positive_env("SQLCTX_DIFFERENTIAL_MIN_CYCLES", "0", allow_zero=True)
    # Keep the original seed/index mapping stable. Add a separate, independently
    # indexed stream for workloads checked against physical reference SQL.
    default_cycles = minimum_cycles or int("SQLCTX_DIFFERENTIAL_CASES" not in os.environ)
    reference_cycles = positive_env("SQLCTX_DIFFERENTIAL_REFERENCE_CYCLES", default_cycles, allow_zero=True)
    basic_count = reference_cycles * len(REFERENCE_FAMILIES)
    interaction_count = reference_cycles * len(INTERACTION_FAMILIES)
    reference_count = basic_count + interaction_count
    start = positive_env("SQLCTX_DIFFERENTIAL_START", "0", allow_zero=True)
    example_limit = positive_env("SQLCTX_DIFFERENTIAL_EXAMPLES", "12", allow_zero=True)
    reduction_budget = positive_env("SQLCTX_DIFFERENTIAL_REDUCTIONS", "100", allow_zero=True)
    output = Path(os.environ.get("SQLCTX_DIFFERENTIAL_OUTPUT", str(tmp_path / "differential")))
    output.mkdir(parents=True, exist_ok=True)
    provenance = runtime_provenance()
    started = perf_counter()
    classes, fingerprints, families, features = Counter(), Counter(), Counter(), Counter()
    timing = Counter()
    selections, execution_successes = Counter(), Counter()
    compile_attempts, compile_successes, cache_hits = Counter(), Counter(), Counter()
    compiler_inputs = set()
    join_inputs, nonempty_joins, rewrite_inputs = Counter(), Counter(), Counter()
    witnessed_joins = Counter()
    reference_inputs, nonempty_references = Counter(), Counter()
    examples = []
    reduction_seconds = 0
    checked = 0

    def report():
        return {
            "runtime": provenance,
            "seed": seed,
            "start": start,
            "requested": (count + reference_count) * variants,
            "requested_model_query_cases": count,
            "requested_reference_cases": reference_count,
            "requested_interaction_cases": interaction_count,
            "reference_inputs": dict(reference_inputs),
            "nonempty_reference_populations": dict(nonempty_references),
            "data_variants_per_input": variants,
            "unique_compiler_inputs": len(compiler_inputs),
            "join_metric_inputs": dict(join_inputs),
            "nonempty_join_metric_populations": dict(nonempty_joins),
            "witnessed_join_metric_populations": dict(witnessed_joins),
            "rewrite_inputs": dict(rewrite_inputs),
            "actual_compile_attempts": dict(compile_attempts),
            "actual_successful_compilations": dict(compile_successes),
            "compilation_cache_hits": dict(cache_hits),
            "checked": checked,
            "checked_populations": checked,
            "passed": checked - sum(classes.values()),
            "failures": dict(classes),
            "fingerprints": dict(fingerprints),
            "families": dict(families),
            "features": dict(features),
            "timing_seconds": dict(timing),
            "reduction_seconds": reduction_seconds,
            "engine_selections": dict(selections),
            "successful_executions": dict(execution_successes),
            "elapsed_seconds": perf_counter() - started,
            "populations_per_second_excluding_reduction": checked
            / max(1e-9, perf_counter() - started - reduction_seconds),
            "examples": examples,
        }

    def cases():
        for index in range(start, start + count):
            yield from population_cases(generate_case(seed, index), variants)
        for index in range(start, start + basic_count):
            yield from population_cases(generate_reference_case(seed, index), variants)
        for index in range(start, start + interaction_count):
            yield from population_cases(generate_interaction_case(seed, index), variants)

    try:
        for case in cases():
            if case.data_variant == 0:
                compiler_inputs.add(hashlib.sha256(runner.compilation_key(case).encode()).hexdigest())
            outcome = runner.evaluate(case, reuse_compilation=variants > 1)
            if not outcome.failure_class:
                if case.data_variant == 0:
                    join_inputs.update(selected_join_metrics(case))
                    if case.rewrite_shape and "rust_rewrite" in outcome.rewrites:
                        rewrite_inputs[case.rewrite_shape] += 1
                    if outcome.reference is not None:
                        reference_inputs[case.family] += 1
                if outcome.python.rows:
                    nonempty_joins.update(selected_join_metrics(case))
                    witnessed_joins.update(witnessed_join_metrics(case, outcome.python.columns, outcome.python.rows))
                    if outcome.reference is not None:
                        nonempty_references[case.family] += 1
            checked += 1
            families[case.family] += 1
            features.update(case.features)
            for engine, result in outcome.routes().items():
                if result:
                    timing[f"{engine}_compile"] += result.compile_seconds
                    timing[f"{engine}_execute"] += result.execute_seconds
                    if result.compilation_reused:
                        cache_hits[engine] += 1
                    elif engine != "reference":
                        compile_attempts[engine] += 1
                    if result.selection and not result.compilation_reused:
                        selections[f"{engine}:{result.selection['engine']}"] += 1
                        if result.stage not in {"compile", "selection"}:
                            compile_successes[engine] += 1
                    if result.stage == "complete":
                        execution_successes[engine] += 1
            if outcome.failure_class:
                classes[outcome.failure_class] += 1
                fingerprint = outcome.fingerprint(case)
                fingerprints[fingerprint] += 1
                if fingerprints[fingerprint] == 1 and len(examples) < example_limit:
                    prefix = f"{seed}-{case.index}-v{case.data_variant}-{fingerprint}"
                    case.write(output / f"{prefix}.original.json")
                    original_outcome = outcome_dict(outcome)
                    (output / f"{prefix}.evidence.json").write_text(
                        json.dumps({"original": original_outcome, "reduction_pending": True}, indent=2) + "\n"
                    )
                    (output / "report.json").write_text(json.dumps(report(), indent=2) + "\n")
                    reduction = None
                    if outcome.failure_class != "invalid_case" and reduction_budget:
                        reduction_started = perf_counter()
                        reduction = minimize(case, runner.evaluate, max_attempts=reduction_budget)
                        reduction_seconds += perf_counter() - reduction_started
                        reduction.case.write(output / f"{prefix}.case.json")
                    else:
                        case.write(output / f"{prefix}.case.json")
                    evidence = {
                        "original": original_outcome,
                        "minimized": outcome_dict(reduction.outcome) if reduction else None,
                        "attempts": reduction.attempts if reduction else 0,
                        "accepted": reduction.accepted if reduction else 0,
                        "budget_exhausted": reduction.exhausted if reduction else False,
                    }
                    (output / f"{prefix}.evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
                    examples.append(
                        {"fingerprint": fingerprint, "class": outcome.failure_class, "fixture": f"{prefix}.case.json"}
                    )
            # Checkpoint long runs so interruption retains useful accounting.
            if checked % 100 == 0:
                (output / "report.json").write_text(json.dumps(report(), indent=2) + "\n")
    finally:
        result = report()
        (output / "report.json").write_text(json.dumps(result, indent=2) + "\n")
        write_ci_summary(result)
        record_property("differential_report", str(output / "report.json"))
        record_property("differential_cases", checked)
    assert not classes, (
        f"Differential failures: {dict(classes)}; {len(fingerprints)} fingerprints; evidence: {output / 'report.json'}"
    )
    check_coverage(result, minimum_cycles)


def replay_paths():
    supplied = os.environ.get("SQLCTX_DIFFERENTIAL_REPLAY")
    if supplied:
        path = Path(supplied)
        return sorted(path.glob("*.case.json")) if path.is_dir() else [path]
    return sorted((Path(__file__).parent / "differential" / "fixtures").glob("*.case.json"))


REPLAY_PATHS = replay_paths()
if REPLAY_PATHS:

    @pytest.mark.parametrize("path", REPLAY_PATHS, ids=lambda path: path.name)
    def test_replay_differential_fixture(runner, path):
        case = Case.read(path)
        outcome = runner.evaluate(case)
        assert outcome.failure_class is None, json.dumps(outcome_dict(outcome), indent=2)

elif os.environ.get("SQLCTX_DIFFERENTIAL_REPLAY"):

    def test_replay_path_contains_fixtures():
        pytest.fail("SQLCTX_DIFFERENTIAL_REPLAY did not contain any *.case.json fixtures")
