"""Build the public query plan from observations of the native compiler."""

import json
from typing import Any

from sqlctx.core.preagg_matcher import PreAggregationMatcher
from sqlctx.core.query_plan import PreaggCandidate, PreaggCheck, QueryPlan
from sqlctx.runtime import authoring_engine


def explain_native(layer: Any, query: dict[str, Any]) -> QueryPlan:
    with authoring_engine("rust"):
        sql, observations = layer._rust_module.capture_rollup_plan(lambda: layer.compile(**query))
        # A typed fallback can leave empty or partial native observations.
        if layer.last_engine_selection["engine"] == "python":
            return layer._explain_python(sql, query)
        return _query_plan(layer, query, sql, json.loads(observations))


def _query_plan(layer: Any, query: dict[str, Any], sql: str, events: list[dict[str, Any]]) -> QueryPlan:
    inputs = next((event for event in events if event["kind"] == "rollup_inputs"), {})
    models = inputs.get("models", [])
    selected = next((event for event in events if event["kind"] == "rollup_selected"), None)
    metrics = [metric.split(".", 1)[-1] for metric in query.get("metrics") or []]
    dimensions = []
    grains: dict[str, list[str | None]] = {}
    for field in query.get("dimensions") or []:
        name = field.split(".", 1)[-1]
        base, sep, grain = name.rpartition("__")
        dimension = base if sep else name
        dimensions.append(dimension)
        grains.setdefault(dimension, []).append(grain if sep else None)

    plan = QueryPlan(sql=sql, metrics=metrics, dimensions=dimensions)
    enabled = query.get("use_preaggregations")
    if not (layer.use_preaggregations if enabled is None else enabled):
        plan.model = models[0] if models else None
        plan.routing_reason = "pre-aggregations not enabled (use_preaggregations=False)"
        return plan
    if selected and selected["route"] == "join_key":
        plan.model = selected["model"]
        plan.used_preaggregation = True
        plan.selected_preagg = selected["name"]
        plan.routing_reason = f"matched '{plan.selected_preagg}' on the join key"
        plan.candidates = [PreaggCandidate(name=selected["name"], matched=True, selected=True)]
        return plan
    if len(models) != 1:
        plan.routing_reason = (
            f"multi-model query ({', '.join(models)}), no matching join rollup"
            if models
            else "query has no single pre-aggregation source"
        )
        return plan
    plan.model = models[0]
    model = layer.get_model(models[0])
    if not model.pre_aggregations:
        plan.routing_reason = "model has no pre-aggregations defined"
        return plan

    # The matcher provides user-readable field diagnostics. Only the native
    # planner knows whether it could actually use a candidate and its score.
    plan.candidates = PreAggregationMatcher(model, dialect=query.get("dialect") or layer.dialect).explain_matching(
        metrics=metrics, dimensions=dimensions, filters=inputs.get("filters"), time_granularities=grains
    )
    evaluations = {
        event["name"]: event for event in events if event["kind"] == "rollup_candidate" and event["model"] == plan.model
    }
    for candidate in plan.candidates:
        evaluation = evaluations.get(candidate.name, {})
        candidate.selected = selected is not None and candidate.name == selected["name"]
        matched = candidate.selected or evaluation.get("query_shape_compatible", False)
        if candidate.matched and not matched:
            candidate.checks.append(PreaggCheck("routing", False, "query requires a source scan"))
        elif matched and not candidate.matched:
            candidate.checks = [check for check in candidate.checks if check.passed]
            candidate.checks.append(PreaggCheck("routing", True, "native planner verified the query shape"))
        candidate.matched = matched
        candidate.score = evaluation.get("score")
        if candidate.selected:
            plan.used_preaggregation = True
            plan.selected_preagg = candidate.name
            plan.routing_reason = f"matched '{candidate.name}' (score: {candidate.score})"

    if not plan.used_preaggregation:
        plan.routing_reason = "no pre-aggregation matched the query"
        if query.get("ungrouped"):
            plan.routing_reason = (
                "ungrouped query, model has no declared primary key for unique rows"
                if not model.primary_key_columns
                else "ungrouped query, no rollup can provide unique rows and all requested metrics"
            )
    return plan
