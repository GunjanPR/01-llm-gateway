set -x
cd "/c/Users/gunja/Desktop/Express/Live Projects/01-llm-gateway"
PY=.venv/Scripts/python.exe
export REDIS_CONTAINER=01-llm-gateway-redis-1 PYTHONIOENCODING=utf-8
date; $PY $SCRATCH/experiments.py overload
date; $PY $SCRATCH/experiments.py coalesce
date; $PY $SCRATCH/experiments.py cpu
date; $PY $SCRATCH/experiments.py streamcpu
date
[ -f results/stream_guard.json ] && cp results/stream_guard.json $SCRATCH/stream_guard.orig.json
$PY scripts/stream_guard_bench.py > $SCRATCH/out/stream_guard_stdout.txt
cp results/stream_guard.json $SCRATCH/out/stream_guard.json
if [ -f $SCRATCH/stream_guard.orig.json ]; then cp $SCRATCH/stream_guard.orig.json results/stream_guard.json; else rm results/stream_guard.json; fi
date; echo DONE
