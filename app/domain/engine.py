from .calibration import parameters, recent_evidence, route_request, detect_mode, CREDIBILITY_MODE
from .ranking import build_view


def _evaluate_legacy(query, records, policy, context):
    """Original fixed-prior smoothing estimator (kept byte-for-byte behavior)."""
    start, end, minute, requirements = route_request(query)
    prior_tries, prior_rate, cost, lookback = parameters(policy)
    trials, arrivals = recent_evidence(records, minute, lookback)
    items = []
    degraded = 0
    for row in records:
        if row.get("kind") != "route" or (row.get("from"), row.get("to")) != (start, end):
            continue
        travel = row.get("minutes")
        guides = row.get("guides")
        if type(travel) is not int or travel <= 0 or not isinstance(guides, list) or not all(
            isinstance(value, str) for value in guides
        ):
            degraded += 1
            continue
        if row.get("available") is not True or requirements - set(guides):
            continue
        key = row["id"]
        arrived = (arrivals[key] + prior_tries * prior_rate) / (trials[key] + prior_tries)
        items.append({"id": key, "title": row.get("title", key), "minutes": travel,
                      "guided_by": guides, "evidence": trials[key], "estimated_arrival": round(arrived, 6),
                      "basis": "local_receipts" if trials[key] else "baseline",
                      "score": round(arrived - cost * travel, 6)})
    items.sort(key=lambda item: (-item["score"], item["minutes"], item["id"]))
    return {"items": items, "degraded_routes": degraded, "receipt_window_minutes": lookback}


def evaluate(query, records, policy, context):
    if detect_mode(policy) == CREDIBILITY_MODE:
        # Compact immutable view: single compaction pass, bisect window counts.
        return build_view(records).evaluate(query, policy, context)
    return _evaluate_legacy(query, records, policy, context)
