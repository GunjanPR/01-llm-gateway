# XTRRAGE re-run, 2026-11-29 (local date 2026-11-28)

Each before/after pair below was measured on this desktop in the same session. The "before"
code is the original commit, checked out in a git worktree and run on this PC. Nothing is
carried over from the laptop or the cloud VM.

* **Hardware:** XTRRAGE, AMD Ryzen 7 9800X3D (8 cores / 16 threads), 31 GB RAM, RTX 5070 Ti 16 GB (driver 621.40), Windows 11 Home, mains power.
* **Software:** main `0d28c88`. Python 3.11.9, FastAPI 0.142.2, uvicorn 0.54.0, httpx 0.28.1, aiohttp 3.14.3. Redis 8 in Docker Desktop. Ollama **0.40.19**.
* **Gateway:** `python -m llm_gateway` on the host, with `PYTHONPATH` set to the `src/` of the commit under test, plus
  `GATEWAY_API_KEYS=k RATE_LIMIT_RPM=0 SEMANTIC_CACHE_ENABLED=false OTEL_EXPORTER_OTLP_ENDPOINT= LEDGER_DATABASE_URL= REDIS_URL=redis://127.0.0.1:6379/9`.
  Mock backends: `scripts/mock_upstream.py` from main.
* **Scripts:** [`scripts/`](scripts/). The original `overload.sh`, `coalesce.sh` and `cpu_bench.sh` are Linux
  scripts (`/proc`, `pkill`, `/tmp/prof/restart.sh`). [`experiments.py`](scripts/experiments.py) runs the
  same steps natively on Windows: same mocks, same `scripts/bench.py` arguments, same round count and alternation.
  Gateway CPU time comes from `GetProcessTimes` on the interpreter process instead of `/proc/<pid>/stat`.
  A venv `python.exe` on Windows is a launcher, so CPU is read from its child interpreter. The first CPU
  attempt read the launcher and got 0; those files are not included.

## a. Overload: load shedding, spillover and cancel-on-disconnect

Same scenario as [2026-10-03-overload](../2026-10-03-overload/README.md). Each mock "GPU" runs 4
requests at once × 200 ms, so it serves at most 20 req/s. The client is `bench.py`, with 600
requests, 64 concurrent, `--no-cache --timeout 2 --warmup 0`. The mocks are restarted before
every run, and there are 2 rounds.
Before = commit `a86949b` (no cap, no cancellation). After = main with `BACKEND_MAX_CONCURRENCY=4 BACKEND_QUEUE_TIMEOUT_SECONDS=1`.

| Setup | Succeeded (round 1 / 2) | Goodput (round 1 / 2) | p95 of successes | What failed |
|---|---|---|---|---|
| 1 server, before | 36 / 36 of 600 | 1.83 / 1.83 req/s | 1.98 / 2.02 s | client timeouts |
| 1 server, after | 203 / 201 | **19.27 / 18.92 req/s** (max 20) | 1.23 / 1.24 s | fast 503 |
| 2 servers, before | 36 / 33 | 1.83 / 1.67 req/s | 1.99 / 1.90 s | client timeouts |
| 2 servers, after | 403 / 408 | **38.03 / 38.66 req/s** (max 40) | 1.24 / 1.24 s | fast 503 |

Original (laptop): 1.9 → 19.3 req/s (1 server) and 38.6 (2 servers). Means here: 1.83 → 19.1 req/s (10.4×) and 1.75 → 38.3 req/s.

## b. Failover with two real Ollama servers

`scripts/failover.py --duration 60 --concurrency 2` (model `llama3.2:1b`, `max_tokens` 8) through the
gateway with `OLLAMA_BASE_URL=http://127.0.0.1:11435,http://127.0.0.1:11434`. The primary is a second
`ollama serve` started with `OLLAMA_HOST=127.0.0.1:11435`; the secondary is the regular Ollama on 11434.
Both share the RTX 5070 Ti. The primary process was killed at t = 20 s ([`failover_run.py`](scripts/failover_run.py)).

| Requests | Succeeded | Availability | Served by primary / secondary | Slowest request |
|---|---|---|---|---|
| **2,531** | **2,531** | **100%** | 874 / 1,657 | 2.35 s |

Original (laptop): 469/469, slowest 3.18 s. The request count is higher because this GPU answers
`llama3.2:1b` in ~40 ms instead of ~250 ms. Traffic moved to the secondary within the 20-25 s window.
The gateway ran at `LOG_LEVEL=warning`, so the number of connection errors absorbed by retries was not
recorded (the laptop run logged 6). Only "after" exists: the original never measured a "before" for failover.

## c. PII redaction on streamed answers

`python scripts/stream_guard_bench.py` ([stream_guard.json](stream_guard.json)): 500 synthetic answers,
2,010 entities, 131,379 chunks of 1-4 characters.

| | Entities that reached the client |
|---|---|
| Before: no redaction | 2,010 / 2,010 |
| Before: redacting each chunk on its own | 2,010 / 2,010 |
| **After: `StreamGuard`** | **0 / 2,010** |

Holdback: median **4** characters, p95 13 (same as the original). In-process redactor CPU: p50 3 µs,
p99 11 µs per chunk.

Gateway CPU per streamed answer (method of the original `cpu_ab.txt`): mock with 0 ms latency and 200
chunks, 1,000 streams at concurrency 16 after a 100-stream warm-up, 3 alternating rounds:

| `GUARDRAIL_OUTPUT_PII` | Gateway CPU per 200-chunk stream |
|---|---|
| off | 1.68 ms (1.84, 1.56, 1.64) |
| redact | 2.48 ms (2.55, 2.31, 2.59) |

That is **0.80 ms per stream, about 4 µs per chunk** (original, on a 4-vCPU cloud VM: 2.26 ms, ~11 µs per chunk).
Windows process times tick every 15.6 ms. Over ~1.7-2.6 s of CPU per run, that is under 1% resolution error.

## d. Gateway CPU per uncached request

Method of [2026-10-03-cpu-profile](../2026-10-03-cpu-profile/README.md): mock with 0 ms latency, `bench.py`
with 3,000 requests at concurrency 32 and `--no-cache`, after a 200-request warm-up. The 4 variants alternate
across 3 rounds, with 0 errors in 36,000 requests.

| Variant | Gateway CPU per request (3 runs) | Mean |
|---|---|---|
| **Before:** `a86949b` (`@app.middleware("http")`, httpx transport) | 6.72, 6.51, 6.60 ms | **6.61 ms** |
| **After:** `cacf4ef` (plain ASGI middleware + aiohttp transport) | 0.74, 0.90, 0.86 ms | **0.83 ms (−87%)** |
| main today (defaults: aiohttp, guardrails on) | 0.90, 0.83, 0.76 ms | 0.83 ms |
| main with `BACKEND_HTTP_TRANSPORT=httpx` | 6.18, 6.12, 6.30 ms | 6.20 ms |

Original (4-vCPU Linux cloud VM): 3.98 → 1.61 ms (−60%). On Windows the httpx/httpcore transport
costs much more per request than on Linux. Switching it to aiohttp accounts for almost all of the
gain here (6.20 ms → 0.83 ms on the same code). The relative gain therefore depends on the OS.
Client throughput (client on the same machine): 139-152 → 154-173 req/s.

## e. Request coalescing

Method of [2026-10-03-coalescing](../2026-10-03-coalescing/README.md): mock with 500 ms and `--parallel 8`, 400
requests, 64 concurrent, `--repeat-ratio 0.8 --warmup 0`, `BACKEND_MAX_CONCURRENCY=0`. The cache (Redis DB 9)
is flushed before every run, and there are 2 rounds. Backend calls come from `llmgw_upstream_latency_seconds_count{route="chat"}`.
Before = `3de4f30` (parent of the coalescing commit). After = main.

| | Backend calls | Throughput | p50 | p95 | Errors |
|---|---|---|---|---|---|
| Before (exact cache only) | 180 / 180 | 33.8 / 33.7 req/s | 0.04 / 0.03 s | 4.01 / 4.06 s | 0 |
| After (coalescing) | **86 / 86** | **67.1 / 66.5 req/s** | 0.62 / 0.48 s | **2.07 / 2.17 s** | 0 |

Original (laptop/VM): 186 → 86 calls, 33 → 68 req/s.

## Files

`overload.jsonl`, `coalesce.jsonl`, `cpu.jsonl`, `streamcpu.jsonl` (one summary row per run), `*_raw.jsonl`
(full `bench.py` output), `failover.jsonl` (per-request detail), `stream_guard.json`, `scripts/`.
