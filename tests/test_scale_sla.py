"""Optional full-scale SLA gate.

The default suite stays fast.  Run the 200k-receipt / 400-route acceptance
checks explicitly with:

    RUN_SCALE_SLA=1 python3 -m pytest tests/test_scale_sla.py -q

The same scenario with HTTP end-to-end latency and server-process peak RSS is
provided by ``python3 -m bench.scale_check`` and ``python3 -m bench.http_bench``.
"""

import os
import resource
import unittest
from pathlib import Path

from bench import scale_lib


@unittest.skipUnless(os.environ.get("RUN_SCALE_SLA"), "set RUN_SCALE_SLA=1 to run the scale gate")
class ScaleSLATests(unittest.TestCase):
    def test_200k_receipts_400_routes_meet_latency_memory_and_reconciliation(self):
        db = os.environ.get("SCALE_DB", "/tmp/catalog-scale-pytest/catalog.sqlite3")
        Path(db).parent.mkdir(parents=True, exist_ok=True)
        service, truth = scale_lib.prepare_database(db)
        reconciliation = scale_lib.reconcile(service, truth)
        latency = scale_lib.run_latency(service, iterations=200, warmup=10)
        peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

        self.assertTrue(reconciliation["gap_within_2pct"], reconciliation)
        self.assertEqual(reconciliation["max_review_gap"], 0.0)
        self.assertEqual(reconciliation["sparse_violations"], [])
        self.assertLessEqual(latency["p95_ms"], 200.0, latency)
        self.assertLessEqual(peak_rss_mb, 384.0, {"peak_rss_mb": peak_rss_mb})


if __name__ == "__main__":
    unittest.main()
