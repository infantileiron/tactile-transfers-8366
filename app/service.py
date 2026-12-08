from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases
from app.access import Actor
from app.db import Store
from app.domain.contracts import (COMMANDS, DEMOS, CALIBRATED_POLICY, CALIBRATION_RECORDS,
                                  OTHER_POLICY, POLICY, PROFILE, RECORDS)
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
import logging
from app.mutations import operate
from app.rankings import RankingRegistry
from app.search import live_search

LOG = logging.getLogger("catalog.service")


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()
        # Immutable per-generation ranking views with an atomic current pointer.
        self.rankings = RankingRegistry()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                result = {"created": False, **current}
            else:
                inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row}
                                      for row in [*RECORDS, *CALIBRATION_RECORDS]])
                calibration_revision = policies.stage(db, CALIBRATED_POLICY, "seed")["revision"]
                legacy_revision = policies.stage(db, POLICY, "seed")["revision"]
                alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
                release = releases.publish(db, calibration_revision, 0, "seed", "seed")
                journal.append(db, "seed", "seed", release["generation"],
                               {"alternate_revision": alternate,
                                "legacy_revision": legacy_revision,
                                "calibration_revision": calibration_revision})
                result = {"created": True, **release}
        # Commit is durable before the derived ranking is swapped in; a failure
        # while building the new view leaves the previous complete view current.
        try:
            self.rankings.activate(self.store)
        except Exception:
            LOG.exception("Failed to activate seeded ranking view")
        return result

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode,
                "generation": release["generation"] if release else 0,
                "ranking_generation": self.rankings.current_generation or 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor, self.rankings)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            result = journal.once(db, actor.name, key, action, body, apply)
        # The mutation transaction is committed.  Build the complete new ranking
        # off the committed snapshot and swap the immutable pointer atomically.
        # If the transaction failed above we never reach this point, so the
        # previous complete ranking remains the active one.
        try:
            self.rankings.activate(self.store)
        except Exception:
            LOG.exception("Ranking activation failed after %s", action)
        return result

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
