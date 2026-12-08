"""Scale SLA + reconciliation gate for the credibility calibration.

Run from the repository root:

    python3 -m bench.scale_check --db /tmp/scale/catalog.sqlite3

Checks the task acceptance at 200,000 receipts / 400 routes:
  * p95 in-process query latency <= 200 ms,
  * peak resident memory <= 384 MiB,
  * every review-mature route's reported arrival is within 2 pp of its
    blind-review ratio (in practice exact, because the review ratio is the anchor),
  * the handful of tiny-sample routes are never reported as exactly 0 or 1.

The HTTP-stack latency and the server-process peak RSS are measured by
``python3 -m bench.http_bench`` against the database prepared here.
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time
from pathlib import Path

from bench import scale_lib


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/tmp/catalog-scale/catalog.sqlite3")
    parser.add_argument("--iterations", type=int, default=300)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--out", default=None, help="Write the JSON report here")
    parser.add_argument("--rebuild", action="store_true",
                        help="Rebuild the scale database even if it exists")
    args = parser.parse_args(argv)

    if args.rebuild:
        import os
        os.environ["SCALE_REBUILD"] = "1"

    started = time.perf_counter()
    service, truth = scale_lib.prepare_database(args.db)
    prep_seconds = time.perf_counter() - started

    reconciliation = scale_lib.reconcile(service, truth)
    latency = scale_lib.run_latency(service, iterations=args.iterations, warmup=args.warmup)
    peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    report = {
        "dataset": {"routes": scale_lib.N_ROUTES, "receipts": scale_lib.N_RECEIPTS,
                    "reviews_per_mature_route": scale_lib.REVIEWS_PER_ROUTE,
                    "sparse_routes": list(scale_lib.SPARSE_ROUTES)},
        "prepare_seconds": round(prep_seconds, 2),
        "latency_inprocess_ms": latency,
        "peak_rss_mb": round(peak_rss_mb, 1),
        "limits": {"p95_ms": 200, "peak_rss_mb": 384, "review_gap": 0.02},
        "reconciliation": reconciliation,
        "passed": (
            latency["p95_ms"] <= 200
            and peak_rss_mb <= 384
            and reconciliation["gap_within_2pct"]
            and not reconciliation["sparse_violations"]
        ),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
