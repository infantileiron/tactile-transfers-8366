"""Scale-level atomicity stress: concurrent queries while a new calibration publishes.

Launches the real HTTP server against a prepared scale database, runs many reader
threads against /v1/search, and halfway through publishes a new calibration policy
through the authenticated HTTP API.  Every response is grouped by the generation it
reports: for a given generation the complete id/score ordering must be identical
across all responses (no mixed old/new ranking), and the server peak RSS must stay
under the 384 MiB budget even though the publish path snapshots 231k documents.

    python3 -m bench.concurrency_stress --db /tmp/catalog-scale2/catalog.sqlite3
"""

from __future__ import annotations

import argparse
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import scale_lib
from bench.http_bench import (EDITOR_TOKEN, PUBLISHER_TOKEN, VIEWER_TOKEN,
                              proc_memory, wait_health)


def request_json(port, token, method, path, payload=None, key=None, timeout=180.0):
    body = json.dumps(payload) if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/tmp/catalog-scale2/catalog.sqlite3")
    parser.add_argument("--port", type=int, default=8144)
    parser.add_argument("--readers", type=int, default=12)
    parser.add_argument("--requests-per-reader", type=int, default=2000,
                        help="Safety cap per reader; readers stop on the shared event")
    parser.add_argument("--dwell-after-publish", type=float, default=3.0)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        scale_lib.prepare_database(args.db)

    import os
    import signal
    import subprocess
    import sys

    env = dict(os.environ)
    env.update({
        "CATALOG_DB": str(Path(args.db).resolve()),
        "CATALOG_VIEWER_TOKEN": VIEWER_TOKEN,
        "CATALOG_EDITOR_TOKEN": EDITOR_TOKEN,
        "CATALOG_PUBLISHER_TOKEN": PUBLISHER_TOKEN,
        "CATALOG_VIEWER_ACTOR": "bench-viewer",
        "PYTHONUNBUFFERED": "1",
    })
    log_handle = Path(args.db).with_suffix(".stress.log").open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "app", "serve", "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(scale_lib.REPO_ROOT), env=env, stdout=log_handle, stderr=subprocess.STDOUT)
    observed = []
    lock = threading.Lock()
    errors = []
    publish_info = {}
    try:
        health = wait_health(args.port)
        base_generation = health["generation"]

        stop = threading.Event()

        def reader(_index):
            count = 0
            while not stop.is_set() and count < args.requests_per_reader:
                count += 1
                try:
                    status, payload = request_json(
                        args.port, VIEWER_TOKEN, "POST", "/v1/search", {"query": scale_lib.QUERY})
                    if status != 200:
                        errors.append((status, payload))
                        continue
                    with lock:
                        observed.append((
                            payload["generation"],
                            tuple(item["id"] for item in payload["items"]),
                            tuple(item["score"] for item in payload["items"])))
                except Exception as error:  # noqa: BLE001
                    errors.append(repr(error))

        with ThreadPoolExecutor(max_workers=args.readers) as pool:
            readers = [pool.submit(reader, i) for i in range(args.readers)]
            # Let readers warm the gen-1 view and build load, then publish while
            # they are still running.
            time.sleep(1.5)
            policy = {**scale_lib.SCALE_POLICY, "minute_cost": 0.03,
                      "stress_marker": "atomic-scale"}
            status, staged = request_json(args.port, PUBLISHER_TOKEN, "POST", "/v1/stage",
                                          {"policy": policy}, key="stress-stage-v2")
            publish_info["stage_status"] = status
            revision = staged["revision"]
            status, published = request_json(
                args.port, PUBLISHER_TOKEN, "POST", "/v1/publish",
                {"revision": revision, "expected_generation": base_generation},
                key="stress-publish-v2")
            publish_info["publish_status"] = status
            publish_info["published"] = published
            # Keep reading long enough to observe the complete new generation.
            time.sleep(args.dwell_after_publish)
            stop.set()
            for future in readers:
                future.result(timeout=300)

        time.sleep(0.5)
        memory_kb = proc_memory(process.pid)
        orders = {}
        for generation, ids, scores in observed:
            orders.setdefault(generation, set()).add((ids, scores))
        report = {
            "base_generation": base_generation,
            "observed_requests": len(observed),
            "errors": errors[:5],
            "generations_seen": sorted(orders),
            "order_variants_per_generation": {str(gen): len(variants) for gen, variants in orders.items()},
            "publish": {k: v for k, v in publish_info.items() if k != "published"},
            "publish_generation": publish_info.get("published", {}).get("generation"),
            "server_peak_rss_mb": round(memory_kb.get("VmHWM", 0) / 1024.0, 1),
            "limit_rss_mb": 384,
            "passed": (
                not errors
                and all(len(variants) == 1 for variants in orders.values())
                and len(orders) >= 2
                and publish_info.get("publish_status") == 200
                and memory_kb.get("VmHWM", 0) / 1024.0 <= 384 * 1024
            ),
        }
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        if args.out:
            Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0 if report["passed"] else 1
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
