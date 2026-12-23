# Go vs Rust backend benchmark: the same order API on Postgres

One small order API, written twice: in **Go** (`net/http` + `pgx`) and in **Rust** (`axum` + `tokio`), with two Rust database drivers (`sqlx` and `tokio-postgres`). Every service runs in a container with the same limits, talks to the same PostgreSQL, and has to return the same JSON.

Built for the companion article:

- English: [Go vs Rust for Backend APIs](https://www.alekseialeinikov.com/en/blog/topics/programming/go-vs-rust-backend-api-benchmark)
- Deutsch: [Go vs Rust im Backend](https://www.alekseialeinikov.com/de/blog/topics/programming/go-vs-rust-backend-api-benchmark-vergleich)

## What it measures

| Endpoint | Work | What it stresses |
|---|---|---|
| `GET /orders/{id}` | one row by primary key | driver round trip |
| `GET /customers/{id}/orders` | 50 rows, newest first | row decoding + JSON encoding |
| `POST /orders` | one `INSERT ... RETURNING` | write path, WAL |
| `POST /analyze` | 2,000 events in a JSON body, group, sort, p95 | pure CPU, no database |

For each service and endpoint:

1. **Peak throughput**: 64 virtual users in a closed loop.
2. **Latency at a fixed rate**: an open-loop arrival rate set to half of the slowest service's peak, so every service gets the same load and slow responses are not hidden (no coordinated omission).
3. **CPU time per request** and **memory** from the container's own cgroup files (`cpu.stat`, `memory.current`, `memory.peak`), plus PostgreSQL CPU per request.

Each measurement is the median of three runs after a discarded warm-up. PostgreSQL is recreated and reseeded for every service.

## Fairness rules

- Same limits for every service: `--cpus 2 --memory 512m`. Both runtimes read the CPU limit on their own (Go sets `GOMAXPROCS`, Tokio sizes its worker pool) and log the thread count at start.
- Same pool: 16 connections, opened up front. Same SQL, prepared statements everywhere.
- Default release builds: `go build` and `cargo build --release`, no profile-guided optimisation, no custom allocator, no LTO.
- `./bench.py verify` sends 251 requests to every service and fails if any JSON answer differs.
- The load generator (k6) runs in the same Docker network, so host port forwarding is not in the path.

## Layout

- `go/`: `main.go`, `Dockerfile`. Set `JSON=v2` to call `encoding/json/v2` directly.
- `rust/`: `src/main.rs` plus one file per driver, picked with a Cargo feature. Set `SQLX_PING=off` to disable the sqlx connection check before each checkout (`test_before_acquire`); the script runs that as its own variant, `rust-sqlx-noping`.
- `db/schema.sql`: 10,000 customers, 500,000 orders.
- `k6/load.js`: one endpoint per run, closed or open loop.
- `bench.py`: build, verify, run, report. Python standard library only. `ONLY=go,rust-sqlx ./bench.py max` limits a step to the named variants.

## Run it

Requirements: Docker and Python 3.

```bash
./bench.py all
```

Or one step at a time: `build`, `verify`, `max`, `rate`, `report`. A full run takes about 35 minutes. Results are written to `/tmp/go-vs-rust-results` (set `OUT_DIR` to change it), never into the repository.

Absolute numbers depend on your machine. Compare the services with each other, and put your own hot endpoint into both services before you decide anything expensive.
