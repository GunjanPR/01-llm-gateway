"""Windows-native harness for the 01 gateway benchmarks (replaces the Linux restart.sh / /proc helpers)."""
from __future__ import annotations
import ctypes, json, os, subprocess, sys, time, urllib.request
from ctypes import wintypes
from pathlib import Path

REPO = Path(r"C:\Users\gunja\Desktop\Express\Live Projects\01-llm-gateway")
PY = str(REPO / ".venv" / "Scripts" / "python.exe")
SCRATCH = Path(__file__).parent
BASE_ENV = {
    "GATEWAY_API_KEYS": "k",
    "RATE_LIMIT_RPM": "0",
    "SEMANTIC_CACHE_ENABLED": "false",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    "LEDGER_DATABASE_URL": "",
    "OLLAMA_MODELS": "*",
    "REDIS_URL": "redis://127.0.0.1:6379/9",
    "LOG_LEVEL": "warning",
    "PYTHONUNBUFFERED": "1",
}

def cpu_seconds(pid: int) -> float:
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
    k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut))
    k32.CloseHandle(h)
    f = lambda t: (t.dwHighDateTime << 32 | t.dwLowDateTime) / 1e7
    return f(kt) + f(ut)

def wait_http(url: str, timeout: float = 60) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2).read(); return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"{url} not up")

def start_mocks(ports, *args) -> list[subprocess.Popen]:
    ps = [subprocess.Popen([PY, str(REPO / "scripts" / "mock_upstream.py"), "--port", str(p), *map(str, args)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for p in ports]
    for p in ports:
        wait_http(f"http://127.0.0.1:{p}/v1/models", 30)
    return ps

def start_gateway(src: Path, env: dict, port: int = 8000, log: str = "gw.log") -> subprocess.Popen:
    e = {**os.environ, **BASE_ENV, **env, "PYTHONPATH": str(src)}
    p = subprocess.Popen([PY, "-m", "llm_gateway", "--host", "127.0.0.1", "--port", str(port)], cwd=str(REPO),
                         env=e, stdout=open(SCRATCH / log, "ab"), stderr=subprocess.STDOUT)
    wait_http(f"http://127.0.0.1:{port}/health", 60)
    return p

def stop(*procs) -> None:
    for p in procs:
        if p and p.poll() is None:
            p.kill(); p.wait()

def flush_redis() -> None:
    subprocess.run(["docker", "exec", REDIS_CONTAINER, "redis-cli", "-n", "9", "FLUSHDB"], check=True,
                   stdout=subprocess.DEVNULL)

REDIS_CONTAINER = os.environ.get("REDIS_CONTAINER", "")

def bench(label: str, out: Path, *args) -> dict:
    subprocess.run([PY, str(REPO / "scripts" / "bench.py"), "--label", label, "--api-key", "k", "--out", str(out), *map(str, args)],
                   check=True, stdout=subprocess.DEVNULL, cwd=str(REPO))
    return json.loads(out.read_text().strip().splitlines()[-1])

def metric_sum(prefix: str, contains: str = "", port: int = 8000) -> float:
    text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics").read().decode()
    return sum(float(l.split()[-1]) for l in text.splitlines() if l.startswith(prefix) and contains in l)

def real_pid(pid: int) -> int:
    """A venv python.exe on Windows is a launcher that runs the base interpreter as a child; return that child."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | Where-Object Name -eq 'python.exe').ProcessId"],
                         capture_output=True, text=True).stdout.split()
    return int(out[0]) if out else pid
