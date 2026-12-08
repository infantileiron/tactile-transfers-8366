import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app import policies, releases
from app.access import Actor
from app.domain.contracts import CALIBRATED_POLICY, DEMOS
from app.domain.engine import evaluate
from app.domain.ranking import build_view
from app.errors import Conflict
from tests.support import CatalogCase, PUBLISHER, VIEWER


def v2_policy(**overrides):
    policy = dict(CALIBRATED_POLICY)
    policy.update({
        "lookback": 10_000_000,
        "review_lookback": 10_000_000,
        "review_min_samples": 20,
        "shrink_tries": 12,
        "minute_cost": 0.0,
    })
    policy.update(overrides)
    return policy


def route_record(rid, minutes=10, guides=("tactile", "step-free"), available=True):
    return {"id": rid, "kind": "route", "title": rid, "from": "A", "to": "B",
            "minutes": minutes, "guides": list(guides), "available": available}


def review_records(route, passes, total, start_minute=1):
    return [{"id": f"RV-{route}-{i}", "kind": "review", "route": route,
             "minute": start_minute + i, "passed": i < passes}
            for i in range(total)]


def receipt_records(route, arrivals, total, start_minute=10_000):
    return [{"id": f"RC-{route}-{i}", "kind": "receipt", "route": route,
             "minute": start_minute + i, "arrived": i < arrivals}
            for i in range(total)]


QUERY = {"from": "A", "to": "B", "required": ["tactile"], "minute": 1_000_000}


class CalibrationMathTests(unittest.TestCase):
    def test_mature_review_routes_match_review_ratio_within_two_percent(self):
        thetas = [0.30, 0.55, 0.70, 0.85, 0.95]
        records = [route_record(f"R{i}", minutes=10 + i) for i in range(len(thetas))]
        expected = {}
        for i, theta in enumerate(thetas):
            rid = f"R{i}"
            review_total, review_passes = 60, round(theta * 60)
            expected[rid] = review_passes / review_total
            records.extend(review_records(rid, review_passes, review_total))
            # Receipt channel is deliberately biased a few points away from the
            # blind review ratio, as in the month-end reconciliation incident.
            biased = min(1.0, max(0.0, theta + 0.06))
            receipt_total, receipt_arrivals = 500, round(biased * 500)
            records.extend(receipt_records(rid, receipt_arrivals, receipt_total))
        result = evaluate(QUERY, records, v2_policy(), {})
        by_id = {item["id"]: item for item in result["items"]}
        self.assertEqual(set(by_id), set(expected))
        for rid, ratio in expected.items():
            item = by_id[rid]
            self.assertEqual(item["review_samples"], 60)
            self.assertLessEqual(abs(item["estimated_arrival"] - ratio), 0.02,
                                 msg=(rid, item["estimated_arrival"], ratio))
            # The anchor is the raw review ratio itself, so the gap is exact.
            self.assertAlmostEqual(item["estimated_arrival"], round(ratio, 6), places=6)

    def test_sparse_routes_are_never_all_pass_or_all_fail(self):
        records = [
            route_record("ALL-PASS", minutes=10),
            route_record("ALL-FAIL", minutes=10),
            route_record("EMPTY", minutes=10),
        ]
        records.extend(receipt_records("ALL-PASS", 2, 2))
        records.extend(review_records("ALL-PASS", 1, 1, start_minute=20_000))
        records.extend(receipt_records("ALL-FAIL", 0, 3))
        result = evaluate(QUERY, records, v2_policy(review_min_samples=10_000), {})
        by_id = {item["id"]: item for item in result["items"]}
        for rid in ("ALL-PASS", "ALL-FAIL", "EMPTY"):
            rate = by_id[rid]["estimated_arrival"]
            self.assertGreater(rate, 0.0, msg=rid)
            self.assertLess(rate, 1.0, msg=rid)
        self.assertGreater(by_id["ALL-FAIL"]["estimated_arrival"], 0.0)
        self.assertLess(by_id["ALL-PASS"]["estimated_arrival"], 1.0)

    def test_credibility_ranking_prefers_well_measured_route(self):
        records = [route_record("STRONG", minutes=10), route_record("LUCKY", minutes=10)]
        # 200 receipts, 80% arrival: well measured.
        records.extend(receipt_records("STRONG", 160, 200))
        # Only two receipts, both successful: a noisy all-pass tiny sample.
        records.extend(receipt_records("LUCKY", 2, 2))
        result = evaluate(QUERY, records, v2_policy(review_min_samples=10_000), {})
        ids = [item["id"] for item in result["items"]]
        self.assertEqual(ids, ["STRONG", "LUCKY"])
        strong, lucky = result["items"]
        self.assertGreater(strong["score"], lucky["score"])
        self.assertGreater(strong["credibility"], lucky["credibility"])
        # The tiny all-pass route must not be reported as a perfect arrival rate.
        self.assertLess(lucky["estimated_arrival"], 1.0)

    def test_mature_review_beats_sparse_all_pass_in_credibility_order(self):
        records = [route_record("MEASURED", minutes=10), route_record("TINY", minutes=10)]
        records.extend(review_records("MEASURED", 48, 60))   # 0.8 with ample sample
        records.extend(receipt_records("TINY", 3, 3))        # 3/3 lucky
        result = evaluate(QUERY, records, v2_policy(), {})
        self.assertEqual([item["id"] for item in result["items"]], ["MEASURED", "TINY"])

    def test_legacy_policy_output_matches_compact_view(self):
        import random
        from app.domain.engine import _evaluate_legacy
        rng = random.Random(20261208)
        policy = {"prior_tries": 4, "prior_rate": 0.65, "lookback": 120, "minute_cost": 0.015}
        query = {"from": "X", "to": "Y", "required": ["tactile"], "minute": 500}
        for _ in range(120):
            records = []
            for r in range(rng.randint(1, 8)):
                rid = f"R{r}"
                records.append(route_record(rid, minutes=rng.randint(1, 30),
                                            guides=rng.choice([["tactile"], ["tactile", "step-free"], ["stairs"]])))
                for _ in range(rng.randint(0, 25)):
                    records.append({"id": f"RC-{rid}-{rng.randrange(10**9)}", "kind": "receipt",
                                    "route": rid, "minute": rng.randint(1, 600),
                                    "arrived": rng.choice([True, False])})
            direct = _evaluate_legacy(query, records, policy, {})
            via_view = build_view(records).evaluate(query, policy, {})
            self.assertEqual(direct, via_view)

    def test_review_record_aliases_and_summary_sheets(self):
        records = [route_record("ALIAS", minutes=10)]
        records.append({"id": "BR-1", "kind": "blind_review", "route": "ALIAS",
                        "minute": 10, "success": True})
        records.append({"id": "BR-2", "kind": "盲测复核", "route": "ALIAS",
                        "minute": 11, "arrived": False})
        records.append({"id": "SUM-1", "kind": "review_summary", "route": "ALIAS",
                        "minute": 12, "samples": 10, "passed": 8})
        result = evaluate(QUERY, records, v2_policy(review_min_samples=5), {})
        item = result["items"][0]
        # 2 individual sheets (1 pass) + summary (10 sheets, 8 passes) = 12 / 9.
        self.assertEqual((item["review_samples"], item["review_passes"]), (12, 9))
        self.assertAlmostEqual(item["estimated_arrival"], 9 / 12, places=6)


class CalibrationServiceTests(CatalogCase):
    def _publish_dataset(self):
        generation = self.seed()
        records = [route_record("SVC-A", minutes=10), route_record("SVC-B", minutes=20),
                   route_record("SVC-C", minutes=5)]
        records.extend(review_records("SVC-A", 40, 40))
        records.extend(review_records("SVC-B", 20, 40))
        records.extend(receipt_records("SVC-C", 1, 1))
        events = [{"id": row["id"], "sequence": 1, "record": row} for row in records]
        self.edit("ingest", {"events": events}, "cal-ingest")
        policy = v2_policy()
        revision = self.edit("stage", {"policy": policy}, "cal-stage")["revision"]
        published = self.edit("publish", {"revision": revision, "expected_generation": generation},
                              "cal-publish")
        return published["generation"], {"from": "A", "to": "B", "required": ["tactile"],
                                         "minute": 1_000_000}

    def test_service_search_uses_review_anchor_and_registry_view(self):
        generation, query = self._publish_dataset()
        result = self.catalog.search(VIEWER, query)
        self.assertEqual(result["generation"], generation)
        by_id = {item["id"]: item for item in result["items"]}
        self.assertAlmostEqual(by_id["SVC-A"]["estimated_arrival"], 1.0, places=6)
        self.assertAlmostEqual(by_id["SVC-B"]["estimated_arrival"], 0.5, places=6)
        self.assertEqual(result["calibration"]["mature_review_routes"], 2)
        # The registry now serves the activated complete view.
        self.assertEqual(self.catalog.rankings.current_generation, generation)

    def test_failed_publish_restores_previous_complete_ranking(self):
        generation = self.seed()
        query = DEMOS[0][0]
        before = self.catalog.search(VIEWER, query)
        with self.assertRaises(Conflict):
            self.edit("publish", {
                "revision": 1, "expected_generation": generation, "require_match": True,
                "examples": [[query, "THIS-ROUTE-DOES-NOT-EXIST"]],
            }, "failed-calibration-release")
        self.assertEqual(self.catalog.status()["generation"], generation)
        self.assertEqual(self.catalog.rankings.current_generation, generation)
        for _ in range(10):
            self.assertEqual(self.catalog.search(VIEWER, query), before)

    def test_registry_build_failure_keeps_previous_view(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            revision = policies.stage(db, {**CALIBRATED_POLICY, "minute_cost": 0.001},
                                      "fault-test")["revision"]
            new_generation = releases.publish(db, revision, generation, "fault-test")["generation"]
        self.assertEqual(self.catalog.rankings.current_generation, generation)
        with patch("app.rankings.build_view", side_effect=RuntimeError("build exploded")):
            with self.assertRaises(RuntimeError):
                self.catalog.rankings.activate(self.catalog.store)
        self.assertEqual(self.catalog.rankings.current_generation, generation)
        self.assertEqual(self.catalog.rankings.activate(self.catalog.store), new_generation)
        self.assertEqual(self.catalog.rankings.current_generation, new_generation)

    def test_concurrent_reads_always_match_the_reported_generation(self):
        base_generation, query = self._publish_dataset()
        stop = threading.Event()
        observed = []
        observed_lock = threading.Lock()
        errors = []

        def reader(_):
            try:
                while not stop.is_set():
                    result = self.catalog.search(VIEWER, query)
                    with observed_lock:
                        observed.append((result["generation"],
                                         tuple(item["id"] for item in result["items"]),
                                         tuple(item["score"] for item in result["items"])))
            except BaseException as error:  # pragma: no cover - reported below
                errors.append(error)

        costs = [0.0, 0.02, 0.04, 0.06, 0.10]

        def publisher():
            current = base_generation
            for index, cost in enumerate(costs):
                revision = self.edit("stage", {"policy": v2_policy(minute_cost=cost)},
                                     f"atomic-stage-{index}")["revision"]
                for attempt in range(5):
                    try:
                        published = self.edit(
                            "publish", {"revision": revision, "expected_generation": current},
                            f"atomic-pub-{index}")
                        current = published["generation"]
                        break
                    except Conflict:
                        current = self.catalog.status()["generation"]
                threading.Event().wait(0.01)
            stop.set()
            return current

        with ThreadPoolExecutor(max_workers=8) as pool:
            readers = [pool.submit(reader, i) for i in range(8)]
            final_generation = publisher()
            for future in readers:
                future.result(timeout=30)
        self.assertFalse(errors, errors)
        self.assertGreaterEqual(len(observed), 50)

        # Every response is a complete ranking of exactly the generation it reports.
        with self.catalog.store.transaction() as db:
            for generation in {gen for gen, _, _ in observed}:
                release = releases.get_release(db, generation)
                rows = releases.checked_snapshot(db, release)
                policy = policies.get(db, release["revision"])
                canonical = build_view([body for _, _, body in rows],
                                       generation=generation).evaluate(query, policy, {})
                canonical_ids = tuple(item["id"] for item in canonical["items"])
                canonical_scores = tuple(item["score"] for item in canonical["items"])
                for gen, ids, scores in observed:
                    if gen == generation:
                        self.assertEqual(ids, canonical_ids)
                        self.assertEqual(scores, canonical_scores)
        # All responses for one generation are the same complete ordering.
        by_generation = {}
        for gen, ids, scores in observed:
            by_generation.setdefault(gen, set()).add((ids, scores))
        for variants in by_generation.values():
            self.assertEqual(len(variants), 1)
        self.assertEqual(self.catalog.status()["generation"], final_generation)
        self.assertGreater(final_generation, base_generation)
        # The cost ladder really produces different complete rankings across versions.
        with self.catalog.store.transaction() as db:
            def order_for(gen):
                release = releases.get_release(db, gen)
                rows = releases.checked_snapshot(db, release)
                policy = policies.get(db, release["revision"])
                result = build_view([body for _, _, body in rows],
                                    generation=gen).evaluate(query, policy, {})
                return tuple((i["id"], i["score"]) for i in result["items"])
            self.assertNotEqual(order_for(base_generation), order_for(final_generation))

    def test_http_concurrent_search_during_publish_is_version_consistent(self):
        import http.client
        import json
        from app.http_api import create_server
        from tests.test_entry_points import PUBLISH_TOKEN, VIEW_TOKEN

        generation, query = self._publish_dataset()
        tokens = {VIEW_TOKEN: VIEWER, PUBLISH_TOKEN: PUBLISHER}
        server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        port = server.server_port
        stop = threading.Event()
        seen = []

        def http_reader():
            while not stop.is_set():
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        conn.request("POST", "/v1/search", json.dumps({"query": query}),
                                      {"Authorization": f"Bearer {VIEW_TOKEN}",
                                       "Content-Type": "application/json"})
                        response = conn.getresponse()
                        body = json.loads(response.read())
                        seen.append((response.status, body.get("generation"),
                                     tuple(i["id"] for i in body.get("items", []))))
                    finally:
                        conn.close()
                except Exception:  # pragma: no cover - connection churn is not expected
                    pass

        readers = [threading.Thread(target=http_reader, daemon=True) for _ in range(6)]
        for reader in readers:
            reader.start()
        revision = self.edit("stage", {"policy": v2_policy(minute_cost=0.2)}, "http-stage")["revision"]
        self.edit("publish", {"revision": revision, "expected_generation": generation},
                  "http-publish")
        threading.Event().wait(0.2)
        stop.set()
        for reader in readers:
            reader.join(5)
        self.assertTrue(seen)
        self.assertTrue(all(status == 200 for status, _, _ in seen))
        self.assertTrue(all(gen is not None for _, gen, _ in seen))
        # Each observed generation yields one stable complete id ordering.
        orders = {}
        for _, gen, ids in seen:
            orders.setdefault(gen, set()).add(ids)
        self.assertTrue(all(len(variants) == 1 for variants in orders.values()))


if __name__ == "__main__":
    unittest.main()
