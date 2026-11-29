"""01 gateway experiments on XTRRAGE. usage: experiments.py overload|cpu|coalesce|streamcpu"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from harness import *  # noqa

WT = SCRATCH / "wt"
SRC = {"main": REPO / "src", "a86949b": WT / "a86949b" / "src", "cacf4ef": WT / "cacf4ef" / "src",
       "3de4f30": WT / "3de4f30" / "src"}
OUT = SCRATCH / "out"; OUT.mkdir(exist_ok=True)

def record(name, row):
    with open(OUT / f"{name}.jsonl", "a") as fh:
        fh.write(json.dumps(row) + "\n")
    print(json.dumps(row), flush=True)

def overload():
    one = {"OLLAMA_BASE_URL": "http://127.0.0.1:9100"}
    two = {"OLLAMA_BASE_URL": "http://127.0.0.1:9100,http://127.0.0.1:9101"}
    cap = {"BACKEND_MAX_CONCURRENCY": "4", "BACKEND_QUEUE_TIMEOUT_SECONDS": "1"}
    runs = [("before-1node", "a86949b", one), ("after-1node", "main", {**one, **cap}),
            ("before-2nodes", "a86949b", two), ("after-2nodes", "main", {**two, **cap})]
    for rnd in (1, 2):
        for label, src, env in runs:
            mocks = start_mocks([9100, 9101], "--delay-ms", 200, "--parallel", 4)
            gw = start_gateway(SRC[src], env)
            try:
                r = bench(label, OUT / "overload_raw.jsonl", "--requests", 600, "--concurrency", 64,
                          "--no-cache", "--timeout", 2, "--warmup", 0)
            finally:
                stop(gw, *mocks)
            ok = r["requests"] - r["errors"]
            record("overload", {"round": rnd, "label": label, "commit": src, "ok": ok, "requests": r["requests"],
                                "goodput_rps": r["throughput_rps"], "p50_s": r["latency_p50_s"],
                                "p95_s": r["latency_p95_s"], "first_error": (r["sample_errors"] or ["-"])[0][:80]})
            time.sleep(1)

def cpu():
    variants = [("before-a86949b", "a86949b", {}), ("after-cacf4ef", "cacf4ef", {}),
                ("main-default", "main", {}), ("main-httpx-transport", "main", {"BACKEND_HTTP_TRANSPORT": "httpx"})]
    mocks = start_mocks([9100], "--delay-ms", 0)
    try:
        for rnd in (1, 2, 3):
            for label, src, env in variants:
                gw = start_gateway(SRC[src], {"OLLAMA_BASE_URL": "http://127.0.0.1:9100", **env})
                try:
                    bench("warm", OUT / "cpu_warm.jsonl", "--requests", 200, "--concurrency", 32, "--no-cache", "--warmup", 0)
                    rp = real_pid(gw.pid); t0 = cpu_seconds(rp)
                    r = bench(label, OUT / "cpu_raw.jsonl", "--requests", 3000, "--concurrency", 32, "--no-cache", "--warmup", 0)
                    t1 = cpu_seconds(rp)
                finally:
                    stop(gw)
                record("cpu", {"round": rnd, "label": label, "commit": src, "n": r["requests"], "errors": r["errors"],
                               "rps": r["throughput_rps"], "p50_ms": r["latency_p50_s"] * 1000,
                               "gw_cpu_ms_per_req": (t1 - t0) * 1000 / r["requests"]})
    finally:
        stop(*mocks)

def streamcpu():
    mocks = start_mocks([9100], "--delay-ms", 0, "--tokens", 200)
    try:
        for rnd in (1, 2, 3):
            for mode in ("off", "redact"):
                gw = start_gateway(SRC["main"], {"OLLAMA_BASE_URL": "http://127.0.0.1:9100", "GUARDRAIL_OUTPUT_PII": mode})
                try:
                    bench("warm", OUT / "streamcpu_warm.jsonl", "--requests", 100, "--concurrency", 16, "--stream", "--no-cache", "--warmup", 0, "--max-tokens", 200)
                    rp = real_pid(gw.pid); t0 = cpu_seconds(rp)
                    r = bench(mode, OUT / "streamcpu_raw.jsonl", "--requests", 1000, "--concurrency", 16, "--stream", "--no-cache", "--warmup", 0, "--max-tokens", 200)
                    t1 = cpu_seconds(rp)
                finally:
                    stop(gw)
                record("streamcpu", {"round": rnd, "mode": mode, "n": r["requests"], "errors": r["errors"],
                                     "cpu_ms_per_req": (t1 - t0) * 1000 / r["requests"]})
    finally:
        stop(*mocks)

def coalesce():
    for rnd in (1, 2):
        for label, src in (("before-3de4f30", "3de4f30"), ("after-main", "main")):
            mocks = start_mocks([9100], "--delay-ms", 500, "--parallel", 8)
            flush_redis()
            gw = start_gateway(SRC[src], {"OLLAMA_BASE_URL": "http://127.0.0.1:9100", "BACKEND_MAX_CONCURRENCY": "0"})
            try:
                r = bench(label, OUT / "coalesce_raw.jsonl", "--requests", 400, "--concurrency", 64,
                          "--repeat-ratio", 0.8, "--warmup", 0)
                calls = metric_sum("llmgw_upstream_latency_seconds_count", 'route="chat"')
            finally:
                stop(gw, *mocks)
            record("coalesce", {"round": rnd, "label": label, "backend_calls": calls, "errors": r["errors"],
                                "rps": r["throughput_rps"], "p50_s": r["latency_p50_s"], "p95_s": r["latency_p95_s"],
                                "cache_hits": r["cache_hits"]})

if __name__ == "__main__":
    globals()[sys.argv[1]]()
