"""Scale fixture and measurement helpers for the credibility calibration.

Generates the month-end review scenario at the stated size:
  * 400 routes (all 河门 -> 展厅, tactile requirement -> every query returns 400),
  * exactly 200,000 verified receipts,
  * 80 blind-review sheets for 394 routes and 1-3 sheets for 6 sparse routes.

Receipt channels are generated with a small bias (a few points) versus the
blind-review truth, reproducing the reconciliation incident.  The calibrated
view must nevertheless report review-anchored rates within 2 percentage points.

Stdlib only.  Importing this module keeps /workspace on sys.path.
"""

from __future__ import annotations

import gc
import json
import math
import random
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import releases  # noqa: E402
from app.domain.contracts import CALIBRATED_POLICY  # noqa: E402
from app.inventory import ingest  # noqa: E402
from app.policies import stage  # noqa: E402
from app.service import CatalogService  # noqa: E402

N_ROUTES = 400
N_RECEIPTS = 200_000
REVIEWS_PER_ROUTE = 80
SPARSE_ROUTES = (394, 395, 396, 397, 398, 399)
SPARSE_RECEIPT_COUNTS = (1, 2, 2, 3, 1, 2)
SPARSE_REVIEW_COUNTS = (0, 1, 2, 1, 0, 2)
QUERY_MINUTE = 43_200  # minute-of-month (30 * 24 * 60)
QUERY = {"from": "河门", "to": "展厅", "required": ["tactile"], "minute": QUERY_MINUTE}

SCALE_POLICY = {
    **CALIBRATED_POLICY,
    "prior_rate": 0.60,
    "minute_cost": 0.015,
    "lookback": QUERY_MINUTE,
    "review_lookback": QUERY_MINUTE,
    "review_min_samples": 30,
    "shrink_tries": 12,
    "credibility_z": 1.96,
}


def percentile(sorted_values, ratio):
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, math.ceil(ratio * len(sorted_values)) - 1))
    return sorted_values[index]


def receipt_counts():
    """Per-route receipt counts summing to exactly N_RECEIPTS."""
    counts = [500] * N_ROUTES
    removed = 0
    for offset, route_index in enumerate(SPARSE_ROUTES):
        tiny = SPARSE_RECEIPT_COUNTS[offset]
        removed += counts[route_index] - tiny
        counts[route_index] = tiny
    extra, remainder = divmod(removed, N_ROUTES - len(SPARSE_ROUTES))
    normal = [r for r in range(N_ROUTES) if r not in SPARSE_ROUTES]
    for route_index in normal:
        counts[route_index] += extra
    for route_index in normal[:remainder]:
        counts[route_index] += 1
    assert sum(counts) == N_RECEIPTS, sum(counts)
    return counts


def generate_dataset(seed=20261208):
    """Return (routes, receipt_events, review_events, review_truth).

    Events are raw ingested records (with their own ids); sequence numbers are
    assigned by the loader in batches.
    """
    rng = random.Random(seed)
    routes = []
    theta = {}
    for r in range(N_ROUTES):
        rid = f"RT-{r:03d}"
        theta[rid] = 0.30 + 0.62 * ((r * 37 + 11) % 100) / 100.0
        guides = ["tactile", "step-free"] if r % 4 else ["tactile", "step-free", "covered"]
        routes.append({"id": rid, "kind": "route", "title": f"触觉换乘线{r:03d}",
                       "from": "河门", "to": "展厅", "minutes": 6 + (r % 18),
                       "guides": guides, "available": True})

    counts = receipt_counts()
    receipt_events = []
    serial = 0
    for r in range(N_ROUTES):
        rid = f"RT-{r:03d}"
        bias = 0.05 * (((r * 13) % 10) / 9.0 - 0.5) * 2  # +/- ~0.05 channel bias
        p = min(0.99, max(0.01, theta[rid] + bias))
        for j in range(counts[r]):
            arrived = rng.random() < p
            minute = 1 + (serial * 37 % QUERY_MINUTE)
            receipt_events.append({"id": f"RC-{serial:08d}", "kind": "receipt",
                                   "route": rid, "minute": minute, "arrived": arrived})
            serial += 1
    assert serial == N_RECEIPTS

    review_events = []
    review_truth = {}
    for r in range(N_ROUTES):
        rid = f"RT-{r:03d}"
        if r in SPARSE_ROUTES:
            n = SPARSE_REVIEW_COUNTS[SPARSE_ROUTES.index(r)]
        else:
            n = REVIEWS_PER_ROUTE
        k = sum(1 for _ in range(n) if rng.random() < theta[rid]) if n else 0
        review_truth[rid] = (n, k)
        for j in range(n):
            review_events.append({
                "id": f"RV-{rid}-{j:03d}", "kind": "review", "route": rid,
                "minute": 1 + ((r * 1000 + j * 7) % QUERY_MINUTE),
                "passed": j < k, "reviewer": "blind-panel"})
    return routes, receipt_events, review_events, review_truth


def _ingest_batches(db, records, batch_size=2000):
    for start in range(0, len(records), batch_size):
        batch = records[start:start + batch_size]
        events = [{"id": row["id"], "sequence": 1, "record": row} for row in batch]
        ingest(db, events)


def prepare_database(db_path, verbose=True):
    """Create (or reuse) a scale database with one published calibration.

    Returns ``(service, review_truth)`` where truth maps route id to
    ``(review_samples, review_passes)``.
    """
    path = Path(db_path)
    if path.exists() and path.stat().st_size > 0 and os.environ.get("SCALE_REBUILD") != "1":
        service = CatalogService(path)
        with service.store.transaction() as db:
            active = releases.active(db)
        if active is not None:
            if verbose:
                print(f"[scale] reusing {path} (generation {active['generation']})")
            return service, generate_dataset()[3]
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    for suffix in ("-wal", "-shm"):
        side = Path(str(path) + suffix)
        if side.exists():
            side.unlink()

    started = time.perf_counter()
    routes, receipts, reviews, truth = generate_dataset()
    service = CatalogService(path)
    with service.store.transaction(write=True) as db:
        _ingest_batches(db, routes)
        _ingest_batches(db, receipts)
        _ingest_batches(db, reviews)
        # Generator structures are no longer needed; release/publish below should
        # not share the high-water mark with 200k retained event dictionaries.
        del routes, receipts, reviews
        gc.collect()
        revision = stage(db, SCALE_POLICY, "scale-bench")["revision"]
        release = releases.publish(db, revision, 0, "scale-bench", "scale")
        generation = release["generation"]
    if verbose:
        print(f"[scale] dataset loaded and published in {time.perf_counter() - started:.1f}s "
              f"(generation {generation})")
    # Build the immutable ranking view once (the same work the first query pays).
    build_started = time.perf_counter()
    service.rankings.activate(service.store)
    if verbose:
        print(f"[scale] ranking view built in {time.perf_counter() - build_started:.3f}s")
    gc.collect()
    return service, truth


def run_latency(service, query=QUERY, iterations=300, warmup=20, actor_name="scale-viewer"):
    from app.access import Actor
    actor = Actor(actor_name, "viewer")
    for _ in range(warmup):
        service.search(actor, query)
    samples = []
    for _ in range(iterations):
        started = time.perf_counter()
        service.search(actor, query)
        samples.append((time.perf_counter() - started) * 1000.0)
    samples.sort()
    return {
        "iterations": iterations,
        "p50_ms": round(percentile(samples, 0.50), 3),
        "p95_ms": round(percentile(samples, 0.95), 3),
        "p99_ms": round(percentile(samples, 0.99), 3),
        "max_ms": round(samples[-1], 3),
    }


def reconcile(service, truth, query=QUERY):
    from app.access import Actor
    result = service.search(Actor("scale-audit", "publisher"), query)
    by_id = {item["id"]: item for item in result["items"]}
    gaps = []
    mature = 0
    sparse_violations = []
    for rid, (n, k) in truth.items():
        item = by_id.get(rid)
        if item is None:
            sparse_violations.append((rid, "missing"))
            continue
        if n >= SCALE_POLICY["review_min_samples"]:
            mature += 1
            ratio = k / n
            gap = abs(item["estimated_arrival"] - ratio)
            gaps.append((rid, gap, item["estimated_arrival"], ratio, n))
        else:
            rate = item["estimated_arrival"]
            if not (0.0 < rate < 1.0):
                sparse_violations.append((rid, rate))
    max_gap = max((gap for _, gap, *_ in gaps), default=0.0)
    return {
        "items_returned": len(result["items"]),
        "mature_routes": mature,
        "max_review_gap": round(max_gap, 6),
        "gap_within_2pct": max_gap <= 0.02,
        "worst_gaps": [
            {"route": rid, "gap": round(gap, 6), "estimated": est, "review_ratio": ratio,
             "review_samples": n}
            for rid, gap, est, ratio, n in sorted(gaps, key=lambda x: -x[1])[:5]
        ],
        "sparse_violations": sparse_violations,
        "calibration": result.get("calibration"),
    }


def peak_rss_mb():
    return round(resource_rss() / 1024.0, 1)


def resource_rss():
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # KiB on Linux


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
