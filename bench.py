#!/usr/bin/env python3
"""Go vs Rust backend benchmark runner (Python standard library + Docker only).

    ./bench.py build     build the three images and print compile time and binary size
    ./bench.py verify    check that all services return identical JSON
    ./bench.py max       peak throughput: 64 virtual users, closed loop
    ./bench.py rate      latency at a fixed arrival rate (half of the slowest service's peak)
    ./bench.py report    print the result tables
    ./bench.py all       everything above, in order

Set ONLY=go,rust-sqlx to run a subset of services in the max and rate steps.
Results go to $OUT_DIR (default: /tmp/go-vs-rust-results), never into the repository.
"""
import json
import os
import random
import re
import statistics
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("OUT_DIR", "/tmp/go-vs-rust-results")
NET = "gvr"
DB_URL = "postgres://postgres:bench@gvr-pg:5432/shop"
CPUS, MEMORY = "2", "512m"
RUNS = 3

# name -> (image, extra env, endpoints)
ALL = ["get", "list", "insert", "analyze"]
SERVICES = {
    "go": ("gvr-go", {}, ALL),
    "go-jsonv2": ("gvr-go", {"JSON": "v2"}, ["list", "analyze"]),
    "rust-sqlx": ("gvr-rust-sqlx", {}, ALL),
    "rust-sqlx-noping": ("gvr-rust-sqlx", {"SQLX_PING": "off"}, ["get", "list", "insert"]),
    "rust-tokio-postgres": ("gvr-rust-tokio-postgres", {}, ALL),
}
BUILDS = {
    "gvr-go": ("go", []),
    "gvr-rust-sqlx": ("rust", ["--build-arg", "DRIVER=driver-sqlx"]),
    "gvr-rust-tokio-postgres": ("rust", ["--build-arg", "DRIVER=driver-tokio-postgres"]),
}


def sh(*cmd, check=True, quiet=False):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        sys.exit(f"FAILED: {' '.join(cmd)}\n{p.stdout}\n{p.stderr}")
    return p.stdout if not quiet else ""


def rm(*names):
    subprocess.run(["docker", "rm", "-f", *names], capture_output=True)


def setup():
    os.makedirs(OUT, exist_ok=True)
    subprocess.run(["docker", "network", "create", NET], capture_output=True)
    path = os.path.join(OUT, "payload.json")
    if not os.path.exists(path):
        rng = random.Random(42)
        categories = ["books", "games", "garden", "grocery", "music", "tools", "toys", "travel"]
        events = [
            {
                "id": i,
                "customer_id": rng.randint(1, 400),
                "category": rng.choice(categories),
                "amount_cents": rng.randint(100, 250000),
                "ts": f"2026-03-{rng.randint(1, 28):02d}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00Z",
                "tags": rng.sample(["gift", "promo", "repeat", "mobile", "web", "b2b"], 2),
            }
            for i in range(1, 2001)
        ]
        with open(path, "w") as f:
            json.dump({"events": events}, f, separators=(",", ":"))


def build():
    setup()
    for image, (folder, args) in BUILDS.items():
        t = time.time()
        p = subprocess.run(
            ["docker", "build", "--progress=plain", "--no-cache", "-t", image, *args, os.path.join(ROOT, folder)],
            capture_output=True, text=True,
        )
        if p.returncode != 0:
            sys.exit(p.stderr[-3000:])
        # The compile step is the RUN line with "go build" / "cargo build"; BuildKit prints "#N DONE 12.3s".
        step = re.search(r"#(\d+) \[build \d+/\d+\] RUN (?:CGO_ENABLED=0 go|cargo) build", p.stderr)
        done = re.search(rf"#{step.group(1)} DONE ([\d.]+)s", p.stderr) if step else None
        size = int(sh("docker", "run", "--rm", "--entrypoint", "stat", image, "-c", "%s", "/api"))
        record = {"phase": "build", "image": image, "compile_s": float(done.group(1)) if done else None,
                  "total_s": round(time.time() - t, 1), "binary_mb": round(size / 1e6, 2)}
        save(record)
        print(record)


def start_pg():
    rm("gvr-pg")
    sh("docker", "run", "-d", "--name", "gvr-pg", "--network", NET, "--shm-size", "1g",
       "-e", "POSTGRES_PASSWORD=bench", "-e", "POSTGRES_DB=shop",
       "-v", f"{ROOT}/db/schema.sql:/docker-entrypoint-initdb.d/schema.sql:ro",
       "postgres:18", "-c", "shared_buffers=512MB", "-c", "max_connections=100")
    for _ in range(240):
        # TCP only: the init server listens on the unix socket, the real one on TCP.
        p = subprocess.run(
            ["docker", "exec", "-e", "PGPASSWORD=bench", "gvr-pg", "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "shop",
             "-Atc", "SELECT count(*) FROM pg_indexes WHERE indexname = 'orders_customer_created'"],
            capture_output=True, text=True)
        if p.stdout.strip() == "1":
            return
        time.sleep(0.5)
    sys.exit("postgres did not become ready")


def start_service(name, publish=None):
    image, env, _ = SERVICES[name]
    container = f"gvr-{name}"
    rm(container)
    cmd = ["docker", "run", "-d", "--name", container, "--network", NET, "--cpus", CPUS, "--memory", MEMORY,
           "-e", f"DATABASE_URL={DB_URL}"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    if publish:
        cmd += ["-p", f"127.0.0.1:{publish}:8080"]
    sh(*cmd, image)
    probe = "exec 3<>/dev/tcp/127.0.0.1/8080 && printf 'GET /health HTTP/1.0\\r\\n\\r\\n' >&3 && grep -q ok <&3"
    for _ in range(100):
        if subprocess.run(["docker", "exec", container, "bash", "-c", probe], capture_output=True).returncode == 0:
            return container
        time.sleep(0.2)
    sys.exit(f"{name} did not start:\n" + sh("docker", "logs", container, check=False))


def cgroup(container):
    """CPU time, throttling and memory of a container, read from its own cgroup v2 files."""
    raw = sh("docker", "exec", container, "sh", "-c",
             "cat /sys/fs/cgroup/cpu.stat; echo current $(cat /sys/fs/cgroup/memory.current); "
             "echo peak $(cat /sys/fs/cgroup/memory.peak)")
    v = dict(line.split() for line in raw.strip().splitlines())
    return {"cpu_s": int(v["usage_usec"]) / 1e6, "throttled_s": int(v["throttled_usec"]) / 1e6,
            "throttled_periods": int(v["nr_throttled"]), "mem_mb": int(v["current"]) / 2**20,
            "peak_mb": int(v["peak"]) / 2**20}


def k6(container, endpoint, mode, duration, rate=None):
    summary = "/work/k6-summary.json"
    env = {"BASE": f"http://{container}:8080", "ENDPOINT": endpoint, "MODE": mode, "DURATION": f"{duration}s",
           "SUMMARY": summary, "RATE": str(rate or 0)}
    cmd = ["docker", "run", "--rm", "--network", NET, "--user", f"{os.getuid()}:{os.getgid()}",
           "-v", f"{ROOT}/k6:/scripts:ro", "-v", f"{OUT}:/work"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    sh(*cmd, "grafana/k6:latest", "run", "--quiet", "--no-usage-report", "/scripts/load.js")
    with open(os.path.join(OUT, "k6-summary.json")) as f:
        return json.load(f)


def save(record):
    with open(os.path.join(OUT, "results.jsonl"), "a") as f:
        f.write(json.dumps(record) + "\n")


def load():
    path = os.path.join(OUT, "results.jsonl")
    return [json.loads(line) for line in open(path)] if os.path.exists(path) else []


def med(values):
    return statistics.median(values)


def rates():
    """Fixed arrival rate per endpoint: half of the slowest service's median peak throughput."""
    peak = {}
    for r in load():
        if r["phase"] == "max" and r["service"] in ("go", "rust-sqlx", "rust-tokio-postgres"):
            peak.setdefault((r["endpoint"], r["service"]), []).append(r["rps"])
    out = {}
    for (endpoint, _), values in peak.items():
        out[endpoint] = min(out.get(endpoint, 1e12), med(values))
    return {e: max(10, int(v / 2 // 10 * 10)) for e, v in out.items()}


def run(mode):
    setup()
    target = rates() if mode == "rate" else {}
    duration = 20 if mode == "rate" else 12
    only = os.environ.get("ONLY", "").split(",") if os.environ.get("ONLY") else list(SERVICES)
    for name, (_, _, endpoints) in SERVICES.items():
        if name not in only:
            continue
        start_pg()
        container = start_service(name)
        time.sleep(5)
        idle = cgroup(container)["mem_mb"]
        for endpoint in endpoints:
            rate = target.get(endpoint)
            k6(container, endpoint, mode, 5, rate)  # warm-up, discarded
            for i in range(RUNS):
                before, db_before = cgroup(container), cgroup("gvr-pg")
                s = k6(container, endpoint, mode, duration, rate)
                after, db_after = cgroup(container), cgroup("gvr-pg")
                lat = s["latency_ms"]
                record = {
                    "phase": mode, "service": name, "endpoint": endpoint, "run": i + 1, "rate": rate,
                    "rps": round(s["rps"], 1), "requests": s["requests"], "failed": s["failed"],
                    "checks_failed": s["checks_failed"], "dropped": s["dropped"],
                    "p50": lat["med"], "p90": lat["p(90)"], "p95": lat["p(95)"], "p99": lat["p(99)"],
                    "p999": lat["p(99.9)"], "max": lat["max"],
                    "cpu_ms_per_req": round((after["cpu_s"] - before["cpu_s"]) * 1000 / s["requests"], 4),
                    "db_cpu_ms_per_req": round((db_after["cpu_s"] - db_before["cpu_s"]) * 1000 / s["requests"], 4),
                    "cpu_cores": round((after["cpu_s"] - before["cpu_s"]) / duration, 2),
                    "throttled_s": round(after["throttled_s"] - before["throttled_s"], 3),
                    "idle_mb": round(idle, 1), "mem_mb": round(after["mem_mb"], 1), "peak_mb": round(after["peak_mb"], 1),
                }
                save(record)
                print(json.dumps(record), flush=True)
        rm(container)
    rm("gvr-pg")


def verify():
    """Every service must return the same JSON for the same request."""
    setup()
    start_pg()
    ports = {}
    for i, name in enumerate(SERVICES):
        start_service(name, publish=18080 + i)
        ports[name] = 18080 + i
    payload = open(os.path.join(OUT, "payload.json"), "rb").read()
    rng = random.Random(7)
    requests = [("GET", f"/orders/{rng.randint(1, 500000)}", None) for _ in range(200)]
    requests += [("GET", f"/customers/{rng.randint(1, 10000)}/orders", None) for _ in range(50)]
    requests += [("POST", "/analyze", payload)]

    def call(port, method, path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, res.read()

    mismatches = byte_identical = 0
    for method, path, body in requests:
        answers = {name: call(port, method, path, body) for name, port in ports.items()}
        parsed = {name: (status, json.loads(raw)) for name, (status, raw) in answers.items()}
        first = next(iter(parsed.values()))
        if any(v != first for v in parsed.values()):
            mismatches += 1
            print("MISMATCH", path, {k: v[1][:200] for k, v in answers.items()})
        elif len({raw for _, raw in answers.values()}) == 1:
            byte_identical += 1
    # Inserts get a new id and timestamp, so compare the shape and the echoed fields only.
    new = json.dumps({"customer_id": 77, "items": 3, "total_cents": 1234}).encode()
    for name, port in ports.items():
        status, raw = call(port, "POST", "/orders", new)
        o = json.loads(raw)
        ok = status == 201 and sorted(o) == ["created_at", "customer_id", "id", "items", "status", "total_cents"] \
            and (o["customer_id"], o["items"], o["total_cents"], o["status"]) == (77, 3, 1234, "new")
        if not ok:
            mismatches += 1
            print("MISMATCH insert", name, raw)
    for name in SERVICES:
        print(name, sh("docker", "logs", f"gvr-{name}", check=False).strip() or
              subprocess.run(["docker", "logs", f"gvr-{name}"], capture_output=True, text=True).stderr.strip())
        rm(f"gvr-{name}")
    rm("gvr-pg")
    print(f"{len(requests)} requests x {len(ports)} services: {mismatches} mismatches, "
          f"{byte_identical} byte-identical")
    if mismatches:
        sys.exit(1)


def report():
    rows = load()
    for r in rows:
        if r["phase"] == "build":
            print(r)
    for mode, cols in (("max", ["rps", "p50", "p99", "cpu_cores", "cpu_ms_per_req", "db_cpu_ms_per_req", "peak_mb"]),
                       ("rate", ["rate", "rps", "p50", "p95", "p99", "p999", "max", "cpu_ms_per_req", "throttled_s",
                                 "dropped", "idle_mb", "mem_mb", "peak_mb"])):
        groups = {}
        for r in rows:
            if r["phase"] == mode:
                groups.setdefault((r["endpoint"], r["service"]), []).append(r)
        if not groups:
            continue
        print(f"\n## {mode} (median of {RUNS} runs)\n| endpoint | service | " + " | ".join(cols) + " | failed |")
        print("|---|---|" + "---|" * (len(cols) + 1))
        for (endpoint, service), rs in sorted(groups.items(), key=lambda kv: (ALL.index(kv[0][0]), kv[0][1])):
            cells = [f"{med([r[c] for r in rs]):.2f}" for c in cols]
            print(f"| {endpoint} | {service} | " + " | ".join(cells) + f" | {sum(r['checks_failed'] for r in rs)} |")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "all"
    steps = {"build": build, "verify": verify, "max": lambda: run("max"), "rate": lambda: run("rate"), "report": report}
    for step in (["build", "verify", "max", "rate", "report"] if command == "all" else [command]):
        steps[step]()
