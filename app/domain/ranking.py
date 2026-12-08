"""Immutable, pre-aggregated ranking views for the next-generation guide.

The published snapshot can contain hundreds of thousands of receipts.  Re-parsing
and scanning every document on each query blows the p95 budget and fragments
memory.  A :class:`RankingView` compacts the snapshot once at publication / first
use into sorted minute arrays and prefix-success counts per route, so a query is
a handful of binary searches plus one pass over the routes matching the
(entry, exit) pair.

A view is immutable and self-contained: every query pins one complete view, so a
concurrent calibration release can never produce a half-old / half-new ranking.
"""

import math
from array import array
from bisect import bisect_right

from .calibration import (
    CREDIBILITY_MODE,
    credibility_settings,
    detect_mode,
    parameters,
    route_request,
)

# Blind-test review sheet shapes accepted by the v2 calibrator.  The canonical
# shape mirrors receipts: {"kind": "review", "route": ..., "minute": int,
# "passed": bool}.  The aliases only widen ingestion compatibility.
REVIEW_KINDS = frozenset({
    "review", "blind_review", "blind-review", "blind review", "blind_test",
    "blindtest", "review_sheet", "review-sheet", "monthly_review",
    "复核单", "盲测复核", "盲测",
})
REVIEW_SUMMARY_KINDS = frozenset({
    "review_summary", "blind_review_summary", "review_sheet_summary", "复核汇总",
})
OUTCOME_FIELDS = ("passed", "arrived", "success", "succeeded", "ok", "pass",
                  "is_passed", "arrival_ok", "passed_review")
SAMPLE_FIELDS = ("samples", "total", "count", "sheets", "review_count", "n")
POSITIVE_FIELDS = ("passed", "passes", "positive", "successes", "success_count",
                   "arrivals", "arrived_count", "k")


def _bool_outcome(row):
    for name in OUTCOME_FIELDS:
        value = row.get(name)
        if type(value) is bool:
            return value
    return None


def _int_field(row, names):
    for name in names:
        value = row.get(name)
        if type(value) is int:
            return value
    return None


class EvidenceSeries:
    """Sorted event minutes with prefix sums of weights and successes."""

    __slots__ = ("minutes", "weight_prefix", "success_prefix", "size")

    def __init__(self, events):
        # events: iterable of (minute:int, weight:int, successes:int)
        ordered = sorted(events, key=lambda event: event[0])
        minutes = array("q")
        weight_prefix = array("q", [0])
        success_prefix = array("q", [0])
        total_weight = 0
        total_success = 0
        for minute, weight, successes in ordered:
            minutes.append(minute)
            total_weight += weight
            total_success += successes
            weight_prefix.append(total_weight)
            success_prefix.append(total_success)
        self.minutes = minutes
        self.weight_prefix = weight_prefix
        self.success_prefix = success_prefix
        self.size = len(ordered)

    def window(self, minute, lookback):
        """Return ``(trials, successes)`` for ``minute-lookback < m <= minute``."""
        if self.size == 0:
            return 0, 0
        lower_bound = minute - lookback
        left = bisect_right(self.minutes, lower_bound)
        right = bisect_right(self.minutes, minute)
        return (self.weight_prefix[right] - self.weight_prefix[left],
                self.success_prefix[right] - self.success_prefix[left])


class RouteSpec:
    __slots__ = ("id", "title", "start", "end", "minutes", "guides", "available",
                 "shape_ok")

    def __init__(self, row):
        key = row.get("id")
        self.id = key
        self.title = row.get("title", key)
        self.start = row.get("from")
        self.end = row.get("to")
        travel = row.get("minutes")
        guides = row.get("guides")
        self.shape_ok = (
            type(travel) is int and travel > 0
            and isinstance(guides, list)
            and all(isinstance(value, str) for value in guides)
        )
        self.minutes = travel
        self.guides = tuple(guides) if isinstance(guides, list) else ()
        # Only an explicit True keeps the route recommendable; closures are
        # represented by available=False / a tombstone.
        self.available = row.get("available") is True


class RankingView:
    """Complete, immutable ranking data for one published generation."""

    def __init__(self, routes, receipts, reviews, generation=None):
        self.routes = routes
        self.receipts = receipts
        self.reviews = reviews
        self.generation = generation

    # -- construction -------------------------------------------------------

    @classmethod
    def from_records(cls, records, generation=None):
        route_specs = []
        receipt_events = {}
        review_events = {}
        for row in records:
            if not isinstance(row, dict):
                continue
            kind = row.get("kind")
            if kind == "route":
                route_specs.append(RouteSpec(row))
                continue
            route = row.get("route")
            minute = row.get("minute")
            if not isinstance(route, str) or type(minute) is not int:
                continue
            if kind == "receipt":
                arrived = row.get("arrived")
                if type(arrived) is bool:
                    receipt_events.setdefault(route, []).append(
                        (minute, 1, 1 if arrived else 0))
            elif kind in REVIEW_KINDS or kind in REVIEW_SUMMARY_KINDS:
                event = cls._review_event(row, kind, minute)
                if event is not None:
                    review_events.setdefault(route, []).append(event)
        receipts = {route: EvidenceSeries(events) for route, events in receipt_events.items()}
        reviews = {route: EvidenceSeries(events) for route, events in review_events.items()}
        return cls(route_specs, receipts, reviews, generation=generation)

    @staticmethod
    def _review_event(row, kind, minute):
        if kind in REVIEW_SUMMARY_KINDS:
            samples = _int_field(row, SAMPLE_FIELDS)
            passed = _int_field(row, POSITIVE_FIELDS)
            if samples is None or passed is None or samples <= 0 or not 0 <= passed <= samples:
                return None
            return (minute, samples, passed)
        outcome = _bool_outcome(row)
        if outcome is None:
            # Aggregated sheet payload carried under an individual-sheet kind.
            samples = _int_field(row, SAMPLE_FIELDS)
            passed = _int_field(row, POSITIVE_FIELDS)
            if samples is not None and passed is not None and samples > 0 and 0 <= passed <= samples:
                return (minute, samples, passed)
            return None
        return (minute, 1, 1 if outcome else 0)

    def series(self, bucket, route):
        return bucket.get(route)

    # -- evaluation ---------------------------------------------------------

    def evaluate(self, query, policy, context=None):
        start, end, minute, requirements = route_request(query)
        if detect_mode(policy) == CREDIBILITY_MODE:
            return self._evaluate_credibility(
                start, end, minute, requirements, credibility_settings(policy))
        return self._evaluate_legacy(start, end, minute, requirements, policy)

    def _evaluate_legacy(self, start, end, minute, requirements, policy):
        prior_tries, prior_rate, cost, lookback = parameters(policy)
        items = []
        degraded = 0
        for route in self.routes:
            if (route.start, route.end) != (start, end):
                continue
            if not route.shape_ok:
                degraded += 1
                continue
            if not route.available or requirements - set(route.guides):
                continue
            key = route.id
            if not isinstance(key, str):
                raise KeyError("id")
            trials_series = self.receipts.get(key)
            trials, arrivals = (trials_series.window(minute, lookback)
                                if trials_series is not None else (0, 0))
            arrived_rate = (arrivals + prior_tries * prior_rate) / (trials + prior_tries)
            items.append({
                "id": key,
                "title": route.title,
                "minutes": route.minutes,
                "guided_by": list(route.guides),
                "evidence": trials,
                "estimated_arrival": round(arrived_rate, 6),
                "basis": "local_receipts" if trials else "baseline",
                "score": round(arrived_rate - cost * route.minutes, 6),
            })
        items.sort(key=lambda item: (-item["score"], item["minutes"], item["id"]))
        return {"items": items, "degraded_routes": degraded,
                "receipt_window_minutes": lookback}

    def _evaluate_credibility(self, start, end, minute, requirements, settings):
        items = []
        degraded = 0
        stats = []
        pooled_weight = 0.0
        pooled_success = 0.0
        for route in self.routes:
            if (route.start, route.end) != (start, end):
                continue
            if not route.shape_ok:
                degraded += 1
                continue
            if not route.available or requirements - set(route.guides):
                continue
            key = route.id
            if not isinstance(key, str):
                raise KeyError("id")
            receipt_series = self.receipts.get(key)
            review_series = self.reviews.get(key)
            receipt_n, receipt_k = (receipt_series.window(minute, settings["lookback"])
                                    if receipt_series is not None else (0, 0))
            review_n, review_k = (review_series.window(minute, settings["review_lookback"])
                                  if review_series is not None else (0, 0))
            stats.append((route, key, receipt_n, receipt_k, review_n, review_k))
            pooled_weight += settings["receipt_weight"] * receipt_n + \
                settings["review_weight"] * review_n
            pooled_success += settings["receipt_weight"] * receipt_k + \
                settings["review_weight"] * review_k

        baseline = settings["prior_rate"]
        if settings["empirical_baseline"] and pooled_weight >= settings["baseline_min_samples"]:
            baseline = pooled_success / pooled_weight if pooled_weight > 0 else baseline

        z = settings["credibility_z"]
        shrink = settings["shrink_tries"]
        mature = 0
        for route, key, receipt_n, receipt_k, review_n, review_k in stats:
            if review_n >= settings["review_min_samples"]:
                # Sufficient blind-review sample: report the measured review
                # ratio directly so the reconciliation gap is zero (well under 2%).
                point = review_k / review_n
                rank_arrival = wilson_lower(review_k, review_n, z)
                basis = "blind_review"
                credibility_n = float(review_n)
                mature += 1
            else:
                weight_n = (settings["review_weight"] * review_n
                            + settings["receipt_weight"] * receipt_n)
                weight_k = (settings["review_weight"] * review_k
                            + settings["receipt_weight"] * receipt_k)
                # Beta shrinkage toward the calibrated baseline.  A half-count
                # Jeffreys floor keeps tiny samples strictly inside (0, 1):
                # sparse routes are never reported as all-pass or all-fail.
                alpha0 = shrink * baseline + 0.5
                beta0 = shrink * (1.0 - baseline) + 0.5
                alpha = alpha0 + weight_k
                beta = beta0 + (weight_n - weight_k)
                point = alpha / (alpha + beta)
                mean = alpha / (alpha + beta)
                variance = alpha * beta / ((alpha + beta) ** 2 * (alpha + beta + 1))
                rank_arrival = max(0.0, mean - z * math.sqrt(max(variance, 0.0)))
                basis = "blended_evidence" if weight_n > 0 else "baseline"
                credibility_n = weight_n
            credibility = credibility_n / (credibility_n + shrink) if shrink > 0 else (
                1.0 if credibility_n > 0 else 0.0)
            score = round(rank_arrival - settings["cost"] * route.minutes, 6)
            items.append({
                "id": key,
                "title": route.title if isinstance(route.title, str) else key,
                "minutes": route.minutes,
                "guided_by": list(route.guides),
                # Backward-compatible evidence count: verified receipts.
                "evidence": receipt_n,
                "receipt_samples": receipt_n,
                "receipt_arrivals": receipt_k,
                "review_samples": review_n,
                "review_passes": review_k,
                "receipt_rate": round(receipt_k / receipt_n, 6) if receipt_n else None,
                "review_rate": round(review_k / review_n, 6) if review_n else None,
                "estimated_arrival": round(point, 6),
                "credible_arrival": round(min(max(rank_arrival, 0.0), 1.0), 6),
                "baseline_rate": round(baseline, 6),
                "credibility": round(min(max(credibility, 0.0), 1.0), 6),
                "basis": basis,
                "score": score,
            })
        items.sort(key=lambda item: (-item["score"], item["minutes"], item["id"]))
        return {
            "items": items,
            "degraded_routes": degraded,
            "receipt_window_minutes": settings["lookback"],
            "calibration": {
                "mode": CREDIBILITY_MODE,
                "review_min_samples": settings["review_min_samples"],
                "review_lookback_minutes": settings["review_lookback"],
                "baseline_rate": round(baseline, 6),
                "mature_review_routes": mature,
                "rank_by": "credible_lower_bound",
            },
        }


def wilson_lower(successes, trials, z=1.96):
    """Wilson score lower bound for a binomial rate."""
    if trials <= 0:
        return 0.0
    p = successes / trials
    z2 = z * z
    denominator = 1.0 + z2 / trials
    centre = p + z2 / (2.0 * trials)
    margin = z * math.sqrt(p * (1.0 - p) / trials + z2 / (4.0 * trials * trials))
    return max(0.0, (centre - margin) / denominator)


def build_view(records, generation=None):
    """Build an immutable :class:`RankingView` from snapshot record bodies."""
    return RankingView.from_records(records, generation=generation)
