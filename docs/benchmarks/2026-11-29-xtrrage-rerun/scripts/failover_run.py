import json, os, subprocess, sys, threading, time, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from harness import *  # noqa
OLLAMA = r"C:\Users\gunja\AppData\Local\Programs\Ollama\ollama.exe"
out = SCRATCH / "out"; out.mkdir(exist_ok=True)
env2 = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11435"}
node2 = subprocess.Popen([OLLAMA, "serve"], env=env2, stdout=open(SCRATCH / "ollama2.log", "ab"), stderr=subprocess.STDOUT)
wait_http("http://127.0.0.1:11435/api/version", 60)
for port in (11435, 11434):  # load llama3.2:1b on both nodes
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/generate", data=json.dumps(
        {"model": "llama3.2:1b", "prompt": "hi", "stream": False, "options": {"num_predict": 1}}).encode(),
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=120).read()
gw = start_gateway(REPO / "src", {"OLLAMA_BASE_URL": "http://127.0.0.1:11435,http://127.0.0.1:11434",
                                  "OLLAMA_MODELS": "llama3.2:1b"}, log="gw_failover.log")
def killer():
    time.sleep(20)
    node2.kill()
    print("killed primary (11435) at t=20s", flush=True)
try:
    threading.Thread(target=killer, daemon=True).start()
    subprocess.run([PY, str(REPO / "scripts" / "failover.py"), "--api-key", "k", "--duration", "60", "--concurrency", "2",
                    "--label", "failover-xtrrage", "--out", str(out / "failover.jsonl")], cwd=str(REPO), check=True)
finally:
    stop(gw, node2)
