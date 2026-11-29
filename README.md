# Production LLM Inference Gateway

An OpenAI-compatible gateway in front of vLLM/Ollama (and optional hosted APIs). It handles routing, caching, rate limiting, fallback, and cost tracking, with full observability.

> Part of the Live Projects portfolio. See [SHARED_STANDARDS.md](../SHARED_STANDARDS.md) for conventions and the milestone definition of done.

## Re-measured on one desktop (2026-11-29)

Every before/after below was run on the same machine in one session (AMD Ryzen 7 9800X3D, RTX 5070 Ti 16 GB, Ollama 0.40.19); the "before" code is the original commit, checked out and run there. Details: [summary.md](docs/benchmarks/2026-11-29-xtrrage-rerun/summary.md).

| Metric | Before | After |
|---|---|---|
| Goodput at 3× overload, 1 server / 2 servers | 1.83 / 1.75 req/s | **19.1 / 38.3 req/s** |
| Failover, primary killed mid-run | not measured | **2,531/2,531 succeeded** |
| Streamed PII entities leaked (500 answers) | 2,010 / 2,010 | **0 / 2,010**, ~4 µs CPU per chunk |
| Gateway CPU per uncached request | 6.61 ms | **0.83 ms (−87%)** |
| Request coalescing: backend calls / throughput | 180 / 33.8 req/s | **86 / 66.8 req/s** |

The overload, CPU and coalescing runs use mock backends to isolate the gateway. On Windows the old httpx transport costs about 6 ms per request, so the CPU saving is larger than on the Linux VM (3.98 → 1.61 ms).

## Overview

Applications that call LLMs directly end up re-implementing auth, retries, caching, and
cost tracking in every service. This gateway puts all of that behind one
**OpenAI-compatible endpoint**. Any OpenAI SDK or HTTP client works unchanged, including
the [Healthcare RAG](../02-healthcare-rag/) project. Requests can go to local models
(Ollama on your GPU, vLLM) or to a hosted provider.

**What it does today**

| Feature | How |
|---|---|
| OpenAI-compatible API | `POST /v1/chat/completions` (JSON + SSE streaming), `POST /v1/embeddings`, `GET /v1/models` |
| Auth | Bearer API keys (`GATEWAY_API_KEYS`), constant-time comparison; with no keys configured, every request is rejected |
| Per-tenant rate limiting | Sliding-window counter per API key in Redis (two one-minute counters, weighted), shared across replicas. A fixed window let a client send 2× its limit across a window boundary; this caps any 60 s span at the limit (+1). Every response carries `x-ratelimit-limit`, `-remaining` and `-reset`; a 429 adds an exact `Retry-After` |
| Routing policies | `cost` (cheapest $/1K tokens), `latency` (lowest observed EWMA latency), `quality` (highest configured score) |
| Reliability | Retries with exponential backoff, fallback to the next backend, and a per-backend circuit breaker. Streams fall back only until the first token arrives. Bad requests (400/413/422) go straight back to the client, without retries. A backend that answers 200 with a non-JSON body (a proxy error page) counts as a failure and is failed over. |
| Load shedding | A per-backend concurrency cap (`BACKEND_MAX_CONCURRENCY`). A full backend spills over to the next one; when all are full, requests queue up to `BACKEND_QUEUE_TIMEOUT_SECONDS`, then get a fast 503 with `Retry-After` instead of a timeout. If a client disconnects, its backend call is cancelled, so the GPU stops generating an answer nobody will read. At 3× overload this kept goodput at the server's maximum instead of collapsing to under 10% of it ([results](#results-gateway-efficiency-and-overload-2026-10-03)). |
| Model aliasing | Maps a public model name to each backend's own name, e.g. `llama3.2` → `llama3.2` on Ollama and `llama-3.1-8b-instant` on Groq, so fallback works across providers |
| Response cache | Exact-match Redis cache keyed by a SHA-256 of the canonical request. Modes: `all`, `deterministic`, `off`. `Cache-Control: no-cache` bypasses it. Entries are kept separate per API key by default (`CACHE_SCOPE=tenant`). Identical requests that arrive while the first is still generating wait for its answer instead of generating it again (request coalescing). |
| Semantic cache | Reuses an answer when a new prompt *means* the same as a cached one: `nomic-embed-text` embeddings, Redis 8 vector search (HNSW, cosine), then an LLM verifier. 27/27 paraphrases hit with 0/34 false hits on the tuning set; 8/10 hits with 0/10 false hits on a held-out set. See [Semantic cache](#semantic-cache). |
| Cost tracking | Token usage from the backend, or estimated if the backend doesn't report it, times $/1K pricing per backend. The cost of each request goes in the `x-gateway-cost-usd` header. |
| Usage ledger | One PostgreSQL row per request: tenant, model, backend, cache result, status, tokens, cost, latency and guardrail findings, including rejected and failed requests. Writes are batched in the background, so they never slow a response. `GET /v1/usage` returns the caller's own totals per model. Every response has an `x-request-id` that matches its row. |
| Guardrails | PII redaction (email, phone, SSN, credit card with a Luhn check, IP address) on prompts and responses, including streamed responses where an entity is split across chunks, and prompt-injection detection (5 rule families). Each can be off, flag/redact, or block; see [Guardrails](#guardrails) |
| Resilience | If Redis goes down, cache and rate limiting are skipped (fail open) and counted in `llmgw_redis_errors_total`; corrupt cache entries are treated as misses. Oversized bodies get 413 (`MAX_REQUEST_BYTES`). An unexpected error returns an OpenAI-style 500 that names the request id. |
| Health | `/health` probes Redis and every backend live and reports `ok` / `degraded` / `down`, with circuit state, in-flight calls, saturation and EWMA latency per backend. Background probes (`HEALTH_CHECK_INTERVAL_SECONDS`) log state changes and feed gauges, so an outage shows up with no traffic. `/livez` and `/readyz` are for Kubernetes. |
| Logging | One access-log line per request: request id, status, latency, tenant, model, backend, cache result. `LOG_FORMAT=json` writes JSON lines that include the trace id. A caller's own `X-Request-ID` is logged as `client_request_id`, so logs line up across services. |
| Metrics | Prometheus `/metrics`: requests by outcome (incl. `shed`, `cancelled`, `coalesced`), latency histograms, TTFT, tokens/s, tokens, spend, cache hits and savings, backend errors, breaker state, in-flight requests per backend, queue wait, load shedding, backend/Redis probe results, Redis errors, responses by route and status class |
| Dashboards | A provisioned Grafana dashboard (24 panels), including per-request gateway overhead, semantic cache outcomes, guardrail events and a load/resilience row |
| Alerts | 13 Prometheus alert rules ([deploy/prometheus/alerts.yml](deploy/prometheus/alerts.yml)): gateway down, backends unreachable, circuit open, Redis down, 5xx rate, backend errors, ledger drops, load shedding, queue wait, gateway overhead, streaming TTFT. Unit-tested with `promtool` in CI; a test fails if a panel or alert queries a metric the gateway doesn't export. |
| Tracing | OpenTelemetry: one trace per request in Jaeger, with spans for guardrails, the exact cache, semantic embed/search/verify, every router attempt, the backend HTTP call and each Redis command. `x-trace-id` on every response; the trace id is also stored in the usage ledger. |

Every response carries `x-request-id`, `x-gateway-backend`, `x-gateway-cache` (`HIT`/`SEMANTIC_HIT`/`COALESCED`/`MISS`/`BYPASS`; semantic hits also send `x-gateway-similarity`),
`x-gateway-cost-usd` and `x-gateway-latency-ms` headers, plus `x-gateway-guardrails` (e.g.
`pii_email=1,injection=ignore_instructions`) when a guardrail fires.

### Semantic cache

The exact cache only helps when a prompt repeats character for character. The semantic
cache also catches rewordings, in two stages:

1. **Candidate search.** Embed the last user message with `nomic-embed-text` (using the
   `search_query:` prefix) and find the nearest stored prompt with Redis KNN. The search is
   limited to the same *scope*: same API key, model, sampling parameters and earlier
   conversation. The match needs cosine similarity of at least `SEMANTIC_CACHE_THRESHOLD`
   (0.86).
2. **Verification.** `llama3.2` (3B) answers YES/NO to "do these two requests need the same
   answer?", using six few-shot examples. Only a YES is served from the cache. At the 0.86 threshold, stage 1 passes all 27
   paraphrases and 17 of 34 near-misses, and the verifier has to reject those 17.

**Why the verifier is needed.** On 61 hand-labelled pairs
([eval/semantic_pairs.jsonl](eval/semantic_pairs.jsonl)), *no similarity threshold* is safe on
its own. "Convert 100 Fahrenheit to Celsius" vs "Convert 100 Celsius to Fahrenheit" scores
**0.996**, higher than almost every true paraphrase. Similarity alone would serve the wrong
conversion. The verifier was chosen by measurement:

| Verifier on the 61 pairs | Paraphrases accepted | Near-misses accepted (wrong answers) | p50 latency |
|---|---|---|---|
| none: threshold 0.92 | 21/27 | 2/34 | – |
| none: threshold 0.93 (no threshold reaches 0 false hits) | 18/27 | 1/34 | – |
| `llama3.2:1b`, few-shot | 19/27 | **26/34** | 38 ms |
| `llama3.2` (3B), zero-shot "strict" prompt | 2/27 | 0/34 | 69 ms |
| **`llama3.2` (3B), few-shot (shipped)** | **27/27** | **0/34** | 68 ms |

**End-to-end through the gateway** ([scripts/semantic_bench.py](scripts/semantic_bench.py)): each
pair runs in its own conversation scope. Prompt A is generated and cached, then prompt B is
sent.

| Set | Paraphrase hits | False hits | Semantic-hit latency (median) | Miss latency (median, 48-token answer) |
|---|---|---|---|---|
| 61 pairs used to choose the threshold and prompt | 27/27 (100%) | 0/34 | 103 ms | 1.77 s |
| **20 held-out pairs, written after the design was fixed** | **8/10 (80%)** | **0/10** | 102 ms | 1.77 s |

On the held-out set, the two missed paraphrases ("table salt" vs "sodium chloride", and a
venv question) are safe misses: the model simply answers again. Treat the held-out
numbers as the realistic estimate. 30 test pairs is a small sample.

**Cost per lookup** (means): embedding 20 ms + vector search 1.6 ms on every cacheable miss,
plus verification 82 ms when a candidate is found. Any failure, such as Redis without vector
search, an embedding error or a verifier error, counts as a miss, never as a failed request.
Settings: `SEMANTIC_CACHE_ENABLED`, `SEMANTIC_CACHE_THRESHOLD`, `SEMANTIC_CACHE_EMBED_MODEL`,
`SEMANTIC_CACHE_VERIFY_MODEL`. Metrics: `llmgw_semantic_cache_total{outcome}`,
`llmgw_semantic_cache_seconds{stage}`, `llmgw_semantic_similarity`.

### Tracing

With `OTEL_EXPORTER_OTLP_ENDPOINT` set (Jaeger from Docker Compose at `http://localhost:4318`),
every request is exported as a trace over OTLP/HTTP:

- **Auto-instrumented:** the FastAPI server span, every httpx call to a backend, every Redis
  command (including `FT.SEARCH`).
- **Gateway spans:** `guardrails.input`, `cache.exact.lookup`, `semantic_cache.embed`,
  `semantic_cache.search`, `semantic_cache.verify`, and one `router.attempt` per backend try,
  with `llmgw.backend` and `llmgw.attempt`. A failed attempt is marked with error status, so
  retries and fallbacks show up directly in the trace.
- **Request attributes:** GenAI semantic conventions (`gen_ai.request.model`,
  `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`) plus `llmgw.cache`,
  `llmgw.backend`, `llmgw.cost_usd` and `llmgw.tenant` (hashed).
- **Correlation:** the response's `x-trace-id` header and the ledger row's `trace_id` column
  hold the same id, so a slow or failed row in `usage_events` links straight to its trace.

![Jaeger trace of a semantic cache hit](docs/jaeger-trace-semantic-hit.png)

*A semantic cache hit in Jaeger (480 ms in total): guardrails 1 ms, exact cache lookup 1 ms,
embedding 33 ms, vector search 1 ms, then the verifier. The verifier call here was cold, at
442 ms; across the 61-pair run it averaged 82 ms.*

**Measured cost:** with tracing on, client-side overhead on 1-token requests was +4.3 ms at p50
(43.1 → 47.4 ms, 3×100 alternating requests), versus +4.2 ms without tracing, so no
measurable change.

### Usage ledger

When `LEDGER_DATABASE_URL` is set, every chat and embeddings request is written to the
`usage_events` table (the schema is created on startup), whether it succeeded, hit the cache,
was blocked by a guardrail, was rate-limited or failed upstream:

| Column | Example |
|---|---|
| `id` | the response's `x-request-id` |
| `tenant` | first 12 hex chars of SHA-256(API key); the key itself is never stored |
| `route`, `model`, `backend` | `chat`, `llama3.2`, `ollama` |
| `cache` | `MISS`, `HIT`, `SEMANTIC_HIT`, `BYPASS` |
| `status` | `200`, `400` (guardrail), `429`, `502` |
| `prompt_tokens`, `completion_tokens`, `cost_usd`, `latency_ms` | `28`, `10`, `0.0`, `6734.9` |
| `guardrails` | `pii_email=1,injection=ignore_instructions` |

Rows go onto an in-memory queue, and a background task writes them with batched `COPY`
(`LEDGER_BATCH_SIZE`, `LEDGER_FLUSH_INTERVAL_SECONDS`). If PostgreSQL is down, rows stay
queued and are retried. Past `LEDGER_MAX_QUEUE`, the oldest rows are dropped and counted in
`llmgw_ledger_dropped_total`, so a database outage never takes the gateway down.

```bash
curl -H "Authorization: Bearer $GATEWAY_KEY" "http://localhost:8000/v1/usage?days=7"
# {"totals": {"requests": 2, "cache_hits": 1, "prompt_tokens": 28, ...},
#  "models": [{"model": "llama3.2", "latency_p50_ms": ..., "latency_p95_ms": ...}]}
```

**Measured cost:** with the ledger and guardrails on, client-side overhead on 1-token requests
was +4.4 ms at p50 (42.5 → 46.9 ms, 3×100 alternating requests), versus +4.2 ms without
them, so no measurable change. All 326 rows were written, with 0 write errors and 0 dropped.

### Guardrails

Guardrails are rule-based and run in-process before the model call, so they add no extra
model round trip.

| Setting | Values (default **bold**) | Effect |
|---|---|---|
| `GUARDRAIL_PII` | off, **redact**, block | Replaces PII in every message with `[REDACTED_<KIND>]` before routing, caching and logging. `block` rejects the request with 400 `guardrail_violation` instead. |
| `GUARDRAIL_OUTPUT_PII` | off, **redact** | Redacts PII in model answers, streamed or not. In a stream, an email or phone number usually arrives in several chunks, so the gateway holds back only the trailing word (and a trailing run of digits) that a later chunk could still complete, and sends the rest redacted. Text runs about one token behind the model; see [stream redaction](docs/benchmarks/2026-10-19-stream-redaction/). |
| `GUARDRAIL_INJECTION` | off, **flag**, block | Checks user and tool messages (not the system prompt) against 5 rule families: ignore-instructions, reveal-system-prompt, role override, jailbreak keywords, chat-template delimiters. `flag` adds a header and a metric; `block` returns 400. |

Every event is counted in `llmgw_guardrail_events_total{direction,kind,action}`, and the time
spent in `llmgw_guardrail_seconds`.

**Limits:** regexes miss unusual PII formats, and the injection rules catch common phrasings,
not every adversarial prompt. A second-stage ML classifier could catch more, at the cost of
added latency. Embedding requests aren't guarded, so RAG documents keep their original text.

## Tech Stack

| Layer | Tools |
|---|---|
| API | FastAPI (async), Uvicorn; backend calls through the httpx API on an aiohttp transport |
| Cache / rate limits | Redis 8 (includes vector search for the semantic cache) |
| Model backends | Ollama (native, GPU), vLLM, any OpenAI-compatible hosted API (e.g. Groq) |
| Observability | Prometheus, Grafana, OpenTelemetry → Jaeger |
| Load testing | `scripts/bench.py` (async httpx: p50/p95/p99, TTFT, throughput) |
| Usage ledger | PostgreSQL 16 (asyncpg, batched `COPY`) |
| Infra | Docker, Docker Compose, GitHub Actions |

## Architecture

| Component | Module | Responsibility |
|---|---|---|
| **API layer** | `main.py` | OpenAI-compatible routes, validation, SSE streaming, OpenAI-style errors |
| **Auth & rate limiter** | `main.py`, `ratelimit.py` | API-key check, per-tenant limit in Redis |
| **Cache** | `cache.py` | Exact-match response cache in Redis |
| **Router** | `router.py` | Ranks backends by policy; retries, fallback, circuit breaker, per-backend concurrency cap with spillover and queueing |
| **Backend adapter** | `backends.py` | One pooled HTTP client per OpenAI-compatible upstream (httpx API, aiohttp transport); maps errors to retryable or client errors |
| **Telemetry** | `metrics.py`, `logs.py` | Prometheus metrics, token accounting, cost; text or JSON logging |
| **Config** | `config.py` | `pydantic-settings` from env / `.env`; builds the backend list |

```
          clients (curl, OpenAI SDKs, 02-healthcare-rag)
                         │  OpenAI-compatible HTTP + Bearer key
                         ▼
┌──────────────────────────────────────────────────────────────┐
│                    LLM Gateway (FastAPI)                     │
│                                                              │
│  auth ─► rate limit ─► cache lookup ──hit──► response        │
│            │               │ miss                            │
│            ▼               ▼                                 │
│          Redis ◄──── router: rank by policy ─► retry ─►      │
│        (counters,     fallback ─► circuit breaker            │
│         cache)            │                                  │
│  /metrics ─► Prometheus ─► Grafana                           │
└───────────────────────────┼──────────────────────────────────┘
              ┌─────────────┼──────────────────┐
              ▼             ▼                  ▼
         vLLM server   Ollama (GPU)    hosted API (Groq, ...)
```

## Setup

### Prerequisites
| Tool | Install (Windows) | Check |
|---|---|---|
| Python 3.11 | `winget install -e --id Python.Python.3.11` | `py -3.11 --version` |
| WSL2 (needed by Docker) | `wsl --install` in an admin PowerShell, then reboot | `wsl --status` |
| Docker Desktop | `winget install -e --id Docker.DockerDesktop` | `docker run --rm hello-world` |
| Ollama | `winget install -e --id Ollama.Ollama` | `ollama list` |
| Models | `ollama pull llama3.2`, `ollama pull llama3.2:1b`, `ollama pull nomic-embed-text` | `ollama list` |
| GNU Make (optional) | `choco install make -y` (admin) | `make --version` |

On macOS/Linux, install the same tools with your package manager. vLLM is optional and
needs Linux or WSL2 with an NVIDIA GPU.

### Install
```bash
git clone https://github.com/GunjanPR/01-llm-gateway.git && cd 01-llm-gateway
py -3.11 -m venv .venv            # macOS/Linux: python3.11 -m venv .venv
source .venv/Scripts/activate     # PowerShell: .venv\Scripts\Activate.ps1; macOS/Linux: source .venv/bin/activate
make install                      # = pip install -e ".[dev]"
```

### Environment config
```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"   # paste into GATEWAY_API_KEYS
```
Every variable is documented in [.env.example](.env.example). The ones you'll most often change:

- `GATEWAY_API_KEYS`: the client keys the gateway accepts. **This is required**; the gateway
  rejects every request if it's empty.
- `POSTGRES_PASSWORD` and `LEDGER_DATABASE_URL`: generate a password the same way and put it
  in both. Docker Compose requires `POSTGRES_PASSWORD`.
- `OLLAMA_MODELS`: the models Ollama serves. A `public=upstream` entry maps a gateway model
  name to an Ollama tag.
- `ROUTING_POLICY`: `cost`, `latency` or `quality`.
- `CACHE_MODE`: `all`, `deterministic` or `off`.
- `BACKEND_MAX_CONCURRENCY`: concurrent calls per backend before spilling over or
  queueing. About twice Ollama's `OLLAMA_NUM_PARALLEL` works well.
- `HOSTED_*`: an optional second provider. Set `HOSTED_BASE_URL`, `HOSTED_API_KEY`,
  `HOSTED_MODELS` (for example `llama3.2=llama-3.1-8b-instant`) and its prices, to get real
  cross-provider fallback.

> **Windows: use `127.0.0.1`, not `localhost`.** Windows resolves `localhost` to IPv6
> (`::1`) first, and Ollama listens only on IPv4. On the RTX 4050 laptop a fresh TCP
> connection to `localhost:11434` took **2,052 ms** (median of 20) against **0.4 ms** for
> `127.0.0.1`, and each new HTTP client connection paid about +267 ms. The gateway
> rewrites `localhost` to `127.0.0.1` in its backend, Redis, Postgres and OTLP URLs
> (`PREFER_IPV4_LOOPBACK=true`, the default), keeps backend connections open for 60 s,
> and opens them at startup. End to end with `.env` still saying `localhost`, a 1-token
> request after 7 s idle went from **590 ms to 344 ms** (direct to Ollama: 343 ms); see
> [Results: localhost fix on the laptop](#results-localhost-fix-on-the-laptop-2026-10-04).

## How to Run

> **Windows note:** `make` isn't installed by default. Use `choco install make`, run from
> **Git Bash**, or run the command shown next to each target in the [Makefile](Makefile).

### 1. Start the infrastructure (Redis, Prometheus, Grafana)
```bash
make up                 # = docker compose up -d redis postgres jaeger prometheus grafana
```

### 2. Start the gateway
Ollama runs natively, so it uses your GPU directly. The gateway runs on the host:
```bash
make run                # = python -m llm_gateway --reload  → http://localhost:8000
```
Or run everything, gateway included, in Docker. Inside a container the gateway reaches
the host's Ollama at `host.docker.internal`:
```bash
make up-all             # = docker compose up -d --build
```

### 3. Call it
```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model": "llama3.2", "messages": [{"role": "user", "content": "Hello"}]}' -i
```
Or use the OpenAI SDK:
```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="<gateway key>")
client.chat.completions.create(model="llama3.2", messages=[{"role": "user", "content": "Hi"}])
```

| URL | What |
|---|---|
| http://localhost:8000/health | Redis and backend reachability, circuit-breaker state |
| http://localhost:8000/metrics | Prometheus metrics |
| http://localhost:8000/livez, /readyz | Kubernetes liveness (process up) and readiness (Redis reachable) |
| http://localhost:8000/docs | OpenAPI UI |
| http://localhost:9090 | Prometheus |
| http://localhost:8000/v1/usage | Your API key's usage per model (needs `LEDGER_DATABASE_URL`) |
| http://localhost:16686 | Jaeger: traces for service `llm-gateway` (search by the `x-trace-id` header) |
| http://localhost:3000 | Grafana: **LLM Gateway** dashboard (admin password from `GRAFANA_ADMIN_PASSWORD`) |

### Tests
```bash
make lint               # ruff check + ruff format --check
make test               # unit tests (no GPU or services needed)
make coverage           # the same with line coverage (91%; CI fails below 85%)
make test-integration   # end-to-end against the running gateway + Redis + Ollama
                        #   needs GATEWAY_TEST_KEY=<one of GATEWAY_API_KEYS> in the environment
```
The unit tests run the real `OpenAICompatibleBackend` against scripted HTTP responses
(`httpx.MockTransport`) and an in-process Redis (`fakeredis`), so CI needs no GPU. The
integration tests in `tests/integration/` hit the real stack.

### Demo
```bash
make demo KEY=<gateway key>      # = python scripts/demo.py --api-key ... --markdown docs/demo.md
```
A scripted walkthrough of every feature against the live stack: health, a cache miss, an exact
hit (1 ms), a reworded question served as a semantic hit (about 0.2 s), a near-miss that
correctly gets a fresh answer, PII redaction, prompt-injection flags, streaming time to first
token, the caller's ledger totals, a Jaeger trace link and a metrics excerpt.
**[docs/demo.md](docs/demo.md)** is the real transcript of a run on the RTX 4050 laptop.

### Benchmarks
```bash
make bench KEY=<gateway key>
```
This runs the same workload four times and appends one JSON line per run to
`results/bench.jsonl`:
1. `direct`: straight to Ollama. This is the baseline.
2. `gateway`: through the gateway with the cache bypassed, to measure gateway overhead.
3. `gateway-cache`: half the prompts repeat an earlier one, to measure the cache's effect.
4. `gateway-stream`: streaming, to measure TTFT.

Each run records p50/p95/p99 latency, TTFT, throughput and tokens/s. See
[scripts/bench.py](scripts/bench.py) for every option.

### Reproduce on a free Kaggle GPU
[notebooks/kaggle_benchmark.ipynb](notebooks/kaggle_benchmark.ipynb) runs the real stack
(Ollama, Redis and the gateway) on a Kaggle T4. It runs the same benchmarks as above
(direct vs gateway, cache effect, streaming TTFT) plus a failover test where a second Ollama
node is killed mid-run. Results are written to `/kaggle/working/results/`: `summary.csv`,
`headline.json`, the raw `bench.jsonl` / `failover.jsonl`, and a metrics snapshot.

1. Create a free account at https://www.kaggle.com and verify your phone number. Kaggle
   only allows internet access from notebooks on verified accounts.
2. **Create → New Notebook → File → Import Notebook**, then upload `kaggle_benchmark.ipynb`.
3. In the notebook's right-hand panel, set **Accelerator: GPU T4 x2** and turn **Internet on**.
4. Make the code available to the notebook in one of two ways:
   - Make this GitHub repo public. The notebook clones it.
   - Or upload a zip of the repo as a Kaggle **Dataset** and attach it through **Add Input**.
     The notebook finds it under `/kaggle/input/`.

   Don't paste GitHub tokens into the notebook.
5. **Run All** (about 15–25 minutes), then download `results/` from the **Output** tab.

## Evaluation & Results

- **Baselines:** the same requests sent directly to the backend (no gateway), and through
  LiteLLM proxy, an existing open-source gateway, to answer "why not use an existing one?".
- **Metrics:** p50/p95 latency overhead the gateway adds, TTFT, completion tokens/s, cache
  hit rate and latency on hits, cost per 1K tokens, and availability when a backend fails.
- **Method:** `scripts/bench.py` with a fixed seed and prompt set. Failover is tested by
  stopping a backend during a run.
- **Hardware:**
  - *Local:* Acer Nitro V 15, RTX 4050 Laptop GPU (6 GB). It runs on USB-C power, so the
    GPU is held to a **20 W power limit** (default 60 W, maximum 75 W). Comparisons between
    direct and gateway stay valid because both run under the same limit, but absolute
    tokens/s are below what this GPU can do.
  - *Desktop (from 2026-11-27):* AMD Ryzen 7 9800X3D, RTX 5070 Ti 16 GB at full power.
  - *Full-speed, reproducible:* the Kaggle notebook above.
- **Raw data:** [docs/benchmarks/2026-10-02-local-usbc/](docs/benchmarks/2026-10-02-local-usbc/)
  (one JSON line per run).

### Results: local, RTX 4050 Laptop at a 20 W cap (measured 2026-10-02)

Setup: Windows 11, Ollama 0.35.0 with `llama3.2` (3B) fully on the GPU, the gateway on the
host (Python 3.11), and Redis in Docker Desktop. The gateway rate limiter was off and the
cache was bypassed (`Cache-Control: no-cache`) except in the cache run. Direct and gateway
runs alternated. **0 errors across 920 benchmark requests.**

| What | Direct to Ollama (baseline) | Through the gateway | Difference |
|---|---|---|---|
| **Overhead:** 1-token completions, 1 client, 3×100 requests, median of run p50s | 41.5 ms | 45.7 ms | **+4.2 ms** at p50, including the extra HTTP hop |
| **Overhead, in-process:** gateway's own histogram, 317 requests | – | p50 < 0.25 ms, p95 < 0.5 ms, mean 0.39 ms | auth, rate-limit check, cache lookup, routing, metrics |
| **Load:** 4 clients, 64-token answers, 2×40 requests, mean of run p50s | 9.53 s | 9.64 s | +1.1%, within run-to-run noise (gateway runs: 9.41 s and 9.86 s) |
| **Load throughput** | 0.42 req/s, 26.5 tok/s | 0.42 req/s, 26.5 tok/s | none |
| **Streaming TTFT:** 1 client, 2×30 requests, mean of run p50s | 56.6 ms | 55.2 ms | no measurable difference at p50; p95 about +7 ms (60 → 68 ms) |
| **Cache:** 50% repeated prompts, 4 clients, 40 requests | – | 17 hits (42.5%); 0.74 req/s vs 0.42 uncached | **+74% throughput**; a hit is served in 1–3 ms instead of ~9.5 s of generation |

**Failover** (`scripts/failover.py`): two Ollama nodes, 2 clients, `llama3.2:1b`, 60 s. The
primary node was killed at t = 20 s.

| Requests | Succeeded | Availability | Errors absorbed by retry/fallback | Slowest request during the switch |
|---|---|---|---|---|
| 469 | 469 | **100%** | 6 connection errors, then the dead node's circuit breaker opened | 3.18 s |

Traffic was served entirely by the primary until it was killed. From the next 5-second
window on, everything went to the second node.

**Summary:** the gateway added **4.2 ms at p50** on 1-token requests across 300 direct and
300 gateway requests. On realistic 64-token requests the difference is within measurement
noise. Its own processing takes **under 0.5 ms for 95% of requests**. With half the prompts
repeated, the cache raised throughput by **74%**. Availability stayed at **100%** when a
backend was killed under load.

**Re-measured on this branch (2026-10-04,** [2026-10-03-overhead](docs/benchmarks/2026-10-03-overhead/)**):**
same method and laptop on AC, with the localhost fix, aiohttp transport and ASGI
middleware. 1-token overhead was **+1.8 ms at p50** (direct 40.8 ms, gateway 42.6 ms,
median of 3×100). Streaming TTFT showed no measurable difference (55.0 vs 54.6 ms). The
in-process histogram put all 306 requests at 1 ms or less and 97.7% at 0.5 ms or less,
mean 0.34 ms (was 0.39 ms). Run-to-run spread on the direct baseline was about 5 ms
(40.8 to 46.0 ms), so read +1.8 vs +4.2 ms as "about 2 to 4 ms", not a precise gain.

### Results: desktop, RTX 5070 Ti (measured 2026-11-27)

Same method, on a desktop: AMD Ryzen 7 9800X3D, RTX 5070 Ti 16 GB at full power, Windows 11,
Ollama 0.35.0 with `llama3.2`, Redis and Postgres in Docker Desktop 4.100.1. **0 errors across
920 benchmark requests.** Raw data and per-run tables:
[docs/benchmarks/2026-11-27-xtrrage/](docs/benchmarks/2026-11-27-xtrrage/summary.md).

| What | Direct to Ollama (baseline) | Through the gateway | Difference |
|---|---|---|---|
| **Overhead:** 1-token completions, 1 client, 3×100 requests, median of run p50s | 16.2 ms | 19.3 ms | **+3.1 ms** at p50 |
| **Overhead, in-process:** gateway's own histogram, 409 requests | – | 50.9% ≤ 0.25 ms, 93.6% ≤ 0.5 ms, mean 0.37 ms | unchanged from the laptop |
| **Load:** 4 clients, 64-token answers, 2×40 requests, mean of run p50s | 0.93 s | 0.92 s | within noise |
| **Load throughput** | 4.24 req/s, 270 tok/s | 4.34 req/s, 276 tok/s | none |
| **Streaming TTFT:** 1 client, 2×30 requests, mean of run p50s | 20.3 ms | 22.9 ms | +2.6 ms |
| **Cache:** 50% repeated prompts, 4 clients, 40 requests | – | 17 hits (42.5%); 10.61 req/s vs 4.34 uncached | **+144% throughput** (one 40-request run) |

The backend is about **10× faster** than on the 20 W laptop (26.5 → about 270 tok/s), part of
it from the laptop's power cap. The gateway's own cost did not change: 0.37 ms in-process and
+3.1 ms client-side, inside the laptop's 2 to 4 ms range. Failover was not re-run here.

![Grafana dashboard during the benchmark and failover runs](docs/grafana-dashboard.png)

*The dashboard during the runs above: load, cache and streaming runs, then the failover
(backend errors spike, the dead node's breaker opens) and the overhead run.*

### Results: against LiteLLM, and the cache-hit sweep (desktop, 2026-11-27)

Ollama 0.40.18 with `llama3.2` on the RTX 5070 Ti, nothing else running; gateway with rate
limiting, semantic cache and trace export off; LiteLLM 1.111.0 proxy with no cache and no
callbacks. **0 errors in 3,100 requests.**
[Details and raw data](docs/benchmarks/2026-11-27-litellm-and-cache-sweep/summary.md).

| 1-token requests, 1 client, 3×100 alternating, median of run p50s | p50 | Added vs direct | req/s |
|---|---:|---:|---:|
| Direct to Ollama | 16.5 ms | – | 60.2 |
| This gateway | 17.4 ms | **+0.9 ms** | 57.1 |
| LiteLLM proxy | 33.6 ms | +17.1 ms | 29.3 |

Under load (64-token answers, 200 requests at 4 and at 16 clients), all three sit at the GPU's
limit of about 4.4 req/s (about 281 tok/s); the gaps there are under 5% from single runs, so
noise. LiteLLM's `ollama_chat/` prefix calls Ollama's native `/api/chat` while the other two
use `/v1`, so part of its gap may be the route, not the proxy. This compares raw proxy cost
only. LiteLLM supports far more providers than this gateway, which is the main reason to choose it.

Exact-cache sweep through the gateway (cache on, 200 requests, 4 clients, 64 tokens, cache
cleared before each run):

| Repeated prompts | Cache hits | p50 | p95 | req/s | vs no repeats |
|---:|---:|---:|---:|---:|---:|
| 0% | 0 | 906 ms | 914 ms | 4.44 | 1.0× |
| 20% | 40 (20%) | 903 ms | 915 ms | 5.70 | 1.3× |
| 40% | 78 (39%) | 685 ms | 914 ms | 7.79 | 1.8× |
| 60% | 111 (56%) | 7.5 ms | 914 ms | 11.02 | 2.5× |
| 80% | 147 (74%) | 4.7 ms | 901 ms | 19.37 | 4.4× |

A further 28 repeats arrived while their original was still generating and were coalesced
(waited for it) rather than counted as hits. The gain is set by the repeat ratio of the
traffic, so these are a range, not a single claim; p95 stays at generation time because misses
still generate.

### Results: vLLM vs Ollama, and the gateway in front of vLLM (desktop, 2026-11-27)

vLLM 0.34.0 (Docker, BF16 `Qwen2.5-3B-Instruct`, 0.8 GPU memory, 4,096 context) vs Ollama
0.40.18 (`qwen2.5:3b`, 4-bit Q4_K_M). The weights differ (BF16 vs 4-bit), so this compares
the two serving setups as you would deploy them, not the engines alone. The backends never
shared the GPU. 200 requests per cell, up to 128 tokens (about 59 generated on average on
both). **0 errors in 1,800 requests.**
[Details and raw data](docs/benchmarks/2026-11-27-vllm/summary.md).

| Clients | Ollama p50 / p95, req/s | vLLM p50 / p95, req/s | Gateway → vLLM p50 / p95, req/s |
|---:|---|---|---|
| 1 | **229 / 315 ms, 4.34** | 496 / 704 ms, 1.97 | 496 / 691 ms, 1.96 |
| 4 | 896 / 1,054 ms, 4.50 | **535 / 802 ms, 7.35** | 528 / 759 ms, 7.29 |
| 16 | 3,505 / 3,938 ms, 4.54 | **554 / 759 ms, 26.13** | 550 / 766 ms, 26.72 |

With one client, Ollama's 4-bit model is about twice as fast. Ollama's throughput stays flat at
about 4.5 req/s, so extra clients just queue; vLLM's batching reaches **5.8× Ollama's
throughput at 16 clients** (1,534 vs 268 tok/s). The crossover is between 1 and 4 clients. The
gateway adds no measurable cost in front of vLLM.

### Guardrail latency (i5-13420H, on AC power, 2026-10-02)

From [scripts/guardrail_bench.py](scripts/guardrail_bench.py), which times input redaction plus
injection checks on a biomedical prompt that contains an email and a phone number.

| Prompt size | p50 | p95 | Before optimization (p50) |
|---|---|---|---|
| 226 chars | 35 µs | 61 µs | 54 µs |
| 2.3k chars | 249 µs | 413 µs | 393 µs |
| 22.7k chars (RAG-sized context) | 2.59 ms | 3.31 ms | 4.18 ms |

Cost grows linearly with prompt size, about 0.11 µs per character. Two changes cut it by 36–38%:
the five PII patterns were merged into one single-pass regex, and each injection rule now
runs only when one of its trigger words is present. Even a 20k-character context costs
under 0.1% of a ~9.5 s generation.

### Results: gateway efficiency and overload (2026-10-03)

These isolate the gateway with `scripts/mock_upstream.py`, an OpenAI-compatible fake
backend with fixed latency and a GPU-like parallelism limit. They ran on a 4-vCPU Linux
VM, not the laptop. Methods and raw data are in each linked folder.

**CPU per request** ([2026-10-03-cpu-profile](docs/benchmarks/2026-10-03-cpu-profile/)),
0 ms backend, 32 concurrent clients. This is the gateway process's CPU time per request,
which sets how much traffic one process can proxy:

| | Cache miss | Cache hit | Streaming |
|---|---|---|---|
| Before | 3.98 ms | 1.63 ms | 4.15 ms |
| After: plain ASGI middleware + aiohttp transport | **1.61 ms (−60%)** | **1.18 ms (−28%)** | **2.15 ms (−48%)** |

py-spy showed Starlette's `BaseHTTPMiddleware` and httpcore's connection-pool scan as the
two largest costs.

**3× overload, clients time out after 2 s** ([2026-10-03-overload](docs/benchmarks/2026-10-03-overload/)).
Each mock server does at most 20 req/s (4 parallel × 200 ms); 64 users, 600 requests:

| | Succeeded | Goodput | p95 of successes |
|---|---|---|---|
| 1 server, before | 36 / 600 | 1.9 req/s | 1.94 s |
| 1 server, with cap + cancellation | 191 / 600 | **19.3 req/s** (max 20) | 1.21 s |
| 2 servers, before | 36 / 600 | 1.8 req/s | 1.97 s |
| 2 servers, with cap + spillover | 367 / 600 | **38.6 req/s** (max 40) | 1.22 s |

Before, timed-out requests kept generating and clogged the server queue, and the second
server sat idle. After, everything admitted finishes within the deadline and the rest get
a fast 503 with `Retry-After`.

**Request coalescing** ([2026-10-03-coalescing](docs/benchmarks/2026-10-03-coalescing/)).
Cold-cache burst, 80% repeated prompts, 64 users, mock GPU with 8 slots × 500 ms:
backend calls **186 → 86**, throughput **33 → 68 req/s**, p95 **4.0 → 2.0–2.4 s**. The
median rose from 0.02 to about 0.5 s, because requests that used to be instant late cache
hits now wait for an in-flight leader.

### Results: PII redaction on streamed answers (2026-10-19)

Streams used to skip output redaction. On 500 synthetic answers with 2,010 PII entities
cut into LLM-sized chunks ([2026-10-19-stream-redaction](docs/benchmarks/2026-10-19-stream-redaction/),
`python scripts/stream_guard_bench.py`):

| | Entities that reached the client |
|---|---|
| Streaming before (no redaction) | 2,010 / 2,010 |
| Redacting each chunk on its own | 2,010 / 2,010 |
| **Chunk-safe redactor (now)** | **0 / 2,010** |

Visible text lags the model by a median of 4 characters (p95: 13). Gateway CPU rises by
about 11 µs per chunk (5.95 → 8.21 ms per 200-chunk stream against a 0 ms mock backend),
about 0.03% of a stream at the laptop's measured 26.5 tokens/s. The same benchmark found
that the one-shot redactor missed 68 of the 2,010 entities when a card or SSN sat next to
another number (a Luhn-failed card candidate swallowed it); that is fixed for prompts and
non-streaming answers too.

**Rate limiting across window boundaries** (simulation with the real limiter on an
in-memory Redis, limit 60/min, [tests/test_cache_ratelimit.py](tests/test_cache_ratelimit.py)):
a client sending 120 requests at the end of one minute and 120 at the start of the next
got **120** requests through in a 60 s span with the old fixed window, and **61** with the
sliding-window counter. At a steady 4× the limit, both admit 60 per minute.

### Results: localhost fix on the laptop (2026-10-04)

RTX 4050 laptop on AC, real Ollama (`llama3.2`, 1-token answers, every prompt unique, cache
bypassed), `.env` left at `OLLAMA_BASE_URL=http://localhost:11434`. Before is `main`,
after is this branch, direct skips the gateway. Two rounds pooled, 0 errors
([2026-10-03-localhost](docs/benchmarks/2026-10-03-localhost/)). Client-measured median
(p95), ms:

| Phase | Before | After | Direct to Ollama |
|---|---|---|---|
| First request after startup | 534 | **179** | 167 |
| After 7 s idle (25 × 2) | 590 (605) | **344 (349)** | 343 (347) |
| Back-to-back (50 × 2) | 44.4 (159) | **38.7 (155)** | 37.6 (153) |
| 8 concurrent (40 × 2) | 270 (476) | **260 (290)** | 266 (273) |

Before paid about 250 ms whenever it opened a backend connection, which is every request
after more than 5 s idle (httpx's default keep-alive) and every new pooled connection
under concurrency. After is within about 10 ms of calling Ollama directly. The 343 ms idle
time for direct calls is Ollama waking the GPU, not the gateway.

### Results: Kaggle T4, full GPU power

Not run. The desktop runs above replace it as the full-power measurement; the notebook
([notebooks/kaggle_benchmark.ipynb](notebooks/kaggle_benchmark.ipynb)) is kept for anyone who
wants to reproduce the numbers on a free GPU.

## Milestones

Milestones follow [SHARED_STANDARDS.md](../SHARED_STANDARDS.md). Each one has a definition of done there.

### M1: Scaffold & baseline
- [x] Repo scaffold: `pyproject.toml`, Makefile, `.gitignore`, `.env.example`
- [x] Smoke test passes (`make test`)
- [x] Baseline verified live: passthrough `/v1/chat/completions` to Ollama (`llama3.2`, RTX 4050)

### M2: Core functionality
- [x] OpenAI-compatible chat + embeddings routes with SSE streaming
- [x] API-key auth
- [x] One adapter for every OpenAI-compatible backend (Ollama, vLLM, hosted); several Ollama nodes via a comma-separated `OLLAMA_BASE_URL`
- [x] Routing policy (cost / latency / quality) with retries, fallback and circuit breaker
- [x] Model aliasing across providers
- [x] Guardrails: PII redaction (input + output), prompt-injection detection; off/flag/redact/block modes

### M3: Data / storage layer
- [x] Redis per-tenant rate limiting (sliding-window counter, `x-ratelimit-*` headers)
- [x] Exact-match response cache (Redis, TTL, modes)
- [x] Semantic cache: embeddings + Redis vector search + LLM verifier, evaluated on tuning and held-out pairs
- [x] Per-tenant cache isolation (`CACHE_SCOPE=tenant` default)
- [x] Usage / cost ledger per tenant (PostgreSQL, batched background writes, `/v1/usage`)

### M4: Evaluation & testing
- [x] Unit tests for router, limiter, caches, config, guardrails and API (91 tests)
- [x] Failure and load tests: load shedding, spillover, disconnect cancellation, coalescing, Redis outage, bad upstream replies, 300 overlapping requests, both HTTP transports over real sockets
- [x] Streaming PII redaction, with a property test that any chunking gives the same output as redacting the whole answer (159 tests total)
- [x] Overload, coalescing and CPU-per-request benchmarks against a mock backend
- [x] Integration tests against the real stack written (`tests/integration/`)
- [x] Integration tests run green against real Ollama + Redis (8/8)
- [x] Benchmark harness (`scripts/bench.py`) with a direct-to-backend baseline
- [x] Failover harness (`scripts/failover.py`) for killing a backend under load
- [x] Kaggle notebook to reproduce benchmarks + failover on a free T4 GPU
- [x] Benchmarks run locally (USB-C, 20 W cap); failover measured (100% availability)
- [x] Benchmarks at full GPU power (RTX 5070 Ti desktop, instead of Kaggle T4), plus LiteLLM and vLLM comparisons

### M5: Observability / monitoring
- [x] Prometheus metrics: TTFT, tokens/sec, p50/p95 latency, cache hit rate, cost
- [x] Grafana dashboard provisioned (`deploy/grafana/`)
- [x] Dashboard verified with live traffic (screenshot in README)
- [x] In-process gateway overhead histogram (`llmgw_gateway_overhead_seconds`)
- [x] OpenTelemetry tracing to Jaeger (gateway, router, cache, guardrail, httpx and Redis spans; trace id in headers and ledger)
- [x] Alert rules (13, promtool-tested in CI), structured access logs, background health probes

### M6: Containerization & CI/CD
- [x] Dockerfile and `docker-compose.yml` (gateway, Redis, Prometheus, Grafana; optional Ollama profile)
- [x] `make up` verified locally (Redis, Prometheus scraping the gateway, Grafana dashboard provisioned)
- [x] `make up-all` verified locally (gateway container → host Ollama, healthy, real completion)
- [x] GitHub Actions: lint, test, image build and container smoke test, and a kind cluster deploy probed through the Service
- [x] Kubernetes manifests (Kustomize: gateway Deployment + HPA + PDB, Redis/Postgres StatefulSets, Jaeger), schema-validated in CI with kubeconform
- [x] Deployed and verified on a local cluster (kind v0.24.0 on Docker Desktop, 2026-10-19): both gateway pods ready, a real completion from host Ollama through `svc/gateway`, and 677/677 `/readyz` calls through the Service succeeded during a rolling restart. The first deploy crash-looped: Kubernetes injected `GATEWAY_PORT=tcp://…` for the `gateway` Service, which the settings parser rejected. Fixed with `enableServiceLinks: false`; kubeconform could not catch it, so CI now deploys to kind too.

### M7: Docs, benchmarks & demo
- [x] README with measured results against the baseline (local, 20 W cap)
- [x] Benchmark report (latency overhead, cache savings, failover) with raw data
- [x] Full-power numbers added (desktop RTX 5070 Ti instead of Kaggle)
- [x] Scripted demo (`make demo`) with a real run transcript in [docs/demo.md](docs/demo.md)
- [ ] Screen recording or public deploy (optional)

## Project Layout
```
01-llm-gateway/
├── src/llm_gateway/
│   ├── guardrails.py      # PII redaction, prompt-injection detection
│   ├── semantic_cache.py  # embeddings + Redis vector search + LLM verifier
│   ├── ledger.py          # PostgreSQL usage ledger (queued, batched writes)
│   ├── tracing.py         # OpenTelemetry setup and helpers
│   ├── __main__.py        # python -m llm_gateway
│   ├── main.py            # FastAPI app factory + routes
│   ├── router.py          # policy ranking, retries, fallback, circuit breaker
│   ├── backends.py        # OpenAI-compatible upstream adapter
│   ├── cache.py           # Redis response cache
│   ├── ratelimit.py       # Redis per-tenant rate limiter
│   ├── metrics.py         # Prometheus metrics, tokens, cost
│   ├── logs.py            # text / JSON logging
│   └── config.py          # settings + backend list
├── tests/                 # unit tests; tests/integration/ = live stack
├── scripts/bench.py       # load test / benchmark
├── scripts/failover.py    # availability while a backend is killed
├── scripts/mock_upstream.py  # fake backend: latency, GPU-like parallelism, error injection
├── scripts/guardrail_bench.py  # guardrail latency by prompt size
├── scripts/semantic_threshold.py  # similarity distribution of labelled pairs
├── scripts/semantic_bench.py      # end-to-end semantic cache evaluation
├── scripts/demo.py        # scripted walkthrough of every feature (make demo)
├── scripts/k8s_secret.py  # Kubernetes Secret from .env (values never printed)
├── eval/                  # labelled prompt pairs (tuning + held-out)
├── notebooks/kaggle_benchmark.ipynb  # reproducible GPU benchmark on Kaggle
├── deploy/                # Prometheus config + alert rules (and tests), Grafana provisioning + dashboard
├── k8s/                   # Kubernetes manifests (kubectl apply -k k8s/), see k8s/README.md
├── .github/workflows/ci.yml
├── Dockerfile
├── docker-compose.yml
├── Makefile
├── pyproject.toml
└── .env.example
```
