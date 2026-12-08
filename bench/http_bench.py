"""End-to-end HTTP latency and server peak-memory benchmark at scale.

First prepare the database once:

    python3 -m bench.scale_check --db /tmp/catalog-scale/catalog.sqlite3 \
        --iterations 50 --out /tmp/scale/inproc.json

Then measure the real HTTP server process:

    python3 -m bench.http_bench --db /tmp/catalog-scale/catalog.sqlite3 \
        --port 8137 --requests 400 --threads 16

The server is launched as ``python3 -m app serve`` with the same stdlib
ThreadingHTTPServer used in production.  Latencies are measured from the
client; peak RSS is read from ``/proc/<pid>/status`` (VmHWM).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import scale_lib

REPO_ROOT = scale_lib.REPO_ROOT
VIEWER_TOKEN = "bench-viewer-token-0123456789abcdef"
EDITOR_TOKEN = "bench-editor-token-0123456789abcdef01"
PUBLISHER_TOKEN = "bench-publisher-token-0123456789abcdef012"


def wait_health(port, timeout=30.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", "/healthz")
                response = conn.getresponse()
                if response.status == 200:
                    return json.loads(response.read())
            finally:
                conn.close()
        except (OSError, http.client.HTTPException):
            time.sleep(0.1)
    raise RuntimeError("server did not become healthy")


def post_search(port, token, query, timeout=10.0):
    body = json.dumps({"query": query})
    started = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", "/v1/search", body,
                     {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read())
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return response.status, elapsed_ms, payload
    finally:
        conn.close()


def proc_memory(pid):
    status = Path(f"/proc/{pid}/status")
    values = {}
    if not status.exists():
        return values
    for line in status.read_text().splitlines():
        if line.startswith(("VmPeak:", "VmHWM:", "VmRSS:")):
            key, _, rest = line.partition(":")
            values[key] = int(rest.strip().split()[0])  # kB
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/tmp/catalog-scale/catalog.sqlite3")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8137)
    parser.add_argument("--requests", type=int, default=400)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        print("[http-bench] database missing; preparing ...", flush=True)
        scale_lib.prepare_database(args.db)

    env = dict(os.environ)
    env.update({
        "CATALOG_DB": str(Path(args.db).resolve()),
        "CATALOG_VIEWER_TOKEN": VIEWER_TOKEN,
        "CATALOG_EDITOR_TOKEN": EDITOR_TOKEN,
        "CATALOG_PUBLISHER_TOKEN": PUBLISHER_TOKEN,
        "CATALOG_VIEWER_ACTOR": "bench-viewer",
        "PYTHONUNBUFFERED": "1",
    })
    log_path = Path(args.db).with_suffix(".server.log")
    log_handle = log_path.open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "app", "serve", "--host", args.host, "--port", str(args.port)],
        cwd=str(REPO_ROOT), env=env, stdout=log_handle, stderr=subprocess.STDOUT)
    report = {"threads": args.threads, "requests": args.requests}
    try:
        health = wait_health(args.port)
        report["health"] = health
        # Warm up: first request builds the registry view in the server process.
        warm_status, warm_ms, warm_payload = post_search(
            args.port, VIEWER_TOKEN, scale_lib.QUERY)
        report["warmup"] = {"status": warm_status, "latency_ms": round(warm_ms, 2),
                            "items": len(warm_payload.get("items", []))}
        for _ in range(args.warmup):
            post_search(args.port, VIEWER_TOKEN, scale_lib.QUERY)

        latencies = []
        statuses = []

        def one(_index):
            status, elapsed, payload = post_search(args.port, VIEWER_TOKEN, scale_lib.QUERY)
            return status, elapsed, len(payload.get("items", []))

        if args.threads <= 1:
            for i in range(args.requests):
                status, elapsed, count = one(i)
                statuses.append(status)
                latencies.append(elapsed)
                assert count == scale_lib.N_ROUTES, count
        else:
            with ThreadPoolExecutor(max_workers=args.threads) as pool:
                for status, elapsed, count in pool.map(one, range(args.requests)):
                    statuses.append(status)
                    latencies.append(elapsed)
                    assert count == scale_lib.N_ROUTES, count
        latencies.sort()
        report["latency_http_ms"] = {
            "p50_ms": round(scale_lib.percentile(latencies, 0.50), 3),
            "p95_ms": round(scale_lib.percentile(latencies, 0.95), 3),
            "p99_ms": round(scale_lib.percentile(latencies, 0.99), 3),
            "max_ms": round(latencies[-1], 3),
            "min_ms": round(latencies[0], 3),
        }
        report["statuses"] = {code: statuses.count(code) for code in sorted(set(statuses))}
        # Let any in-flight allocations settle, then read the high-water mark.
        time.sleep(0.2)
        memory_kb = proc_memory(process.pid)
        report["server_memory_kb"] = memory_kb
        report["server_peak_rss_mb"] = round(memory_kb.get("VmHWM", 0) / 1024.0, 1)
        report["limits"] = {"p95_ms": 200, "server_peak_rss_mb": 384}
        report["passed"] = (
            report["latency_http_ms"]["p95_ms"] <= 200
            and report["server_peak_rss_mb"] <= 384
            and all(code == 200 for code in statuses)
        )
        text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
        print(text)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        return 0 if report["passed"] else 1
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log_handle.close()
        print(f"[http-bench] server log: {log_path}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
