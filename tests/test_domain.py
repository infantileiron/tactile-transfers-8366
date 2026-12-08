import unittest

from app.domain.contracts import DEMOS, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


class GuideTests(unittest.TestCase):
    def search(self, index=0, records=RECORDS):
        return evaluate(DEMOS[index][0], records, POLICY, {})

    def test_smoothing_uses_verified_arrivals(self):
        first = self.search()["items"][0]
        self.assertEqual((first["id"], first["evidence"], first["estimated_arrival"]), ("TG-COVER", 4, .825))

    def test_baseline_when_evidence_expires(self):
        self.assertEqual(self.search(1)["items"][0]["basis"], "baseline")

    def test_missing_access_requirement_returns_empty(self):
        self.assertEqual(self.search(2)["items"], [])

    def test_future_receipt_does_not_count(self):
        extra = {"kind": "receipt", "route": "TG-RIVER", "minute": 496, "arrived": True}
        self.assertEqual(self.search(records=RECORDS + [extra]), self.search())

    def test_damaged_route_degrades(self):
        damaged = [{**row, "minutes": False} if row["id"] == "TG-COVER" else row for row in RECORDS]
        result = self.search(records=damaged)
        self.assertEqual((result["degraded_routes"], result["items"][0]["id"]), (1, "TG-RIVER"))

    def test_duplicate_receipt_is_not_a_second_vote(self):
        payload = {"route": "TG-RIVER", "minute": 493, "arrived": False, "receipt": "check-1"}
        actor = {"actor": "station-a"}
        saved = apply("verify-arrival", payload, RECORDS, POLICY, actor)
        self.assertEqual(apply("verify-arrival", payload, RECORDS + saved["changes"], POLICY, actor)["changes"], [])
        with self.assertRaises(ValueError):
            apply("verify-arrival", {**payload, "arrived": True}, RECORDS + saved["changes"], POLICY, actor)

    def test_closure_overrides_positive_calibration(self):
        changed = apply("close-route", {"route": "TG-COVER", "reason": "路面维修"}, RECORDS, POLICY, {})
        rows = [changed["changes"][0] if row["id"] == "TG-COVER" else row for row in RECORDS]
        self.assertNotIn("TG-COVER", [item["id"] for item in self.search(records=rows)["items"]])
