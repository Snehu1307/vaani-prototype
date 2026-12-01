#!/bin/bash
# VAANI container entrypoint.
#   serve            llama-server (SLM) + live ingest + web UI on :8000
#   backfill         build 6 weeks of history in /data
#   ask "question"   one query from the CLI (starts the SLM if a model is present)
#   eval             run the evaluation question set, write /results
#   live             replay today's trip over the emulated buses into the store
#   safety           demonstrate the safety wall (blocked UDS writes, listen-only CAN)
set -e
MODEL="${VAANI_SLM:-/opt/vaani/models/qwen2.5-1.5b-instruct-q4_k_m.gguf}"
THREADS="${VAANI_THREADS:-2}"

start_llm() {
  if [ -f "$MODEL" ] && [ "${VAANI_NO_LLM:-0}" != "1" ]; then
    /app/llama-server -m "$MODEL" -t "$THREADS" -tb "$THREADS" -c 4096 -np 2 -b 256 -ub 256 --cache-ram 0 -ctxcp 0 --no-repack \
      --host 127.0.0.1 --port 8080 --no-webui --log-disable >/tmp/llama.log 2>&1 &
    for i in $(seq 1 120); do
      curl -sf http://127.0.0.1:8080/health >/dev/null 2>&1 && return 0
      sleep 0.5
    done
    echo "llama-server did not come up" >&2; tail -20 /tmp/llama.log >&2
  fi
}

cmd="${1:-serve}"; shift || true
case "$cmd" in
  backfill) exec python -m vaani.ingest.backfill ;;
  ask)      start_llm; exec python -m vaani.cli "$@" ;;
  eval)     start_llm; exec python -m eval.run_eval "$@" ;;
  live)     exec python -m vaani.ingest.live "$@" ;;
  safety)   exec python -m vaani.ingest.safety_demo "$@" ;;
  serve)    start_llm; exec python -m vaani.api.server "$@" ;;
  shell)    exec /bin/bash ;;
  *)        exec "$cmd" "$@" ;;
esac
