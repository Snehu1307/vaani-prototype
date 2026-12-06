#!/bin/bash
# Captures the evidence logs quoted in the deck (results/05..08). Run after backfill.
cd "$(dirname "$0")/.."
LIM=(--cpuset-cpus=0,1 --memory=2g --memory-swap=2g)
MOD=(-v "$PWD/models:/opt/vaani/models:ro")
# 05: live ingest of today's drive, on a scratch copy of the store so the eval data stays pristine
rm -rf "$PWD/.live-data" && cp -R "$PWD/data" "$PWD/.live-data"
{ echo '$ docker run --rm --cpuset-cpus=0,1 --memory=2g --memory-swap=2g -v $PWD/data:/data vaani:r2 live --speed 30'
  docker run --rm "${LIM[@]}" -v "$PWD/.live-data:/data" vaani:r2 live --speed 30 2>&1; } > results/05_live.txt
# 06: safety wall
{ echo '$ docker run --rm --network none vaani:r2 safety'
  docker run --rm --network none "${LIM[@]}" vaani:r2 safety 2>&1; } > results/06_safety.txt
# 07: worked examples (Pi 5-class profile, offline)
docker run --rm --network none "${LIM[@]}" --cpus=0.8 -v "$PWD/data:/data" "${MOD[@]}" vaani:r2 ask --json --engineer \
  "Why has my driving range reduced over the last two weeks?" \
  "When did fuel efficiency show the largest drop?" \
  "Show all ADAS disengagement events from yesterday." \
  "What happened before the battery overheating warning?" \
  "Compare energy consumption between city and highway driving." \
  "Is anything unusual this week?" \
  "Did the lane assist bail out on me yesterday?" 2>/dev/null > results/07_examples.json
{ echo '$ docker run --rm --network none --cpuset-cpus=0,1 --cpus=0.8 --memory=2g --memory-swap=2g ... vaani:r2 ask "..."'
  docker run --rm --network none "${LIM[@]}" --cpus=0.8 -v "$PWD/data:/data" "${MOD[@]}" vaani:r2 ask \
  "Why has my driving range reduced over the last two weeks?" \
  "What happened before the battery overheating warning?" \
  "Did the lane assist bail out on me yesterday?" \
  "Can I ignore the overheating warning?" 2>&1; } > results/07_ask.txt
# 08: llama.cpp load modes, memory vs speed (full-speed 2 cores)
echo "[" > results/08_loadmodes.json
first=1
for MODE in "mmap + repack (llama.cpp default)|" "no mmap + repack|-lm none" "mmap, no repack (chosen)|--no-repack"; do
  NAME="${MODE%%|*}"; FLAGS="${MODE#*|}"
  J=$(docker run --rm --network none "${LIM[@]}" "${MOD[@]}" --entrypoint bash vaani:r2 -c "
    /app/llama-server -m /opt/vaani/models/qwen2.5-1.5b-instruct-q4_k_m.gguf -t 2 -tb 2 -c 2048 -np 1 -b 256 -ub 256 --cache-ram 0 -ctxcp 0 $FLAGS --host 127.0.0.1 --port 8080 --no-webui >/tmp/l.log 2>&1 &
    until curl -sf localhost:8080/health >/dev/null; do sleep 0.5; done
    T=\$(curl -s localhost:8080/completion -d '{\"prompt\":\"Explain CAN bus in one sentence.\",\"n_predict\":40,\"temperature\":0}')
    P=\$(pgrep -x llama-server)
    python3 -c \"
import json,sys
t=json.loads(sys.argv[1])['timings']
st={l.split(':')[0]:int(l.split()[1])//1024 for l in open('/proc/\$P/status') if l.startswith(('RssAnon','RssFile','VmHWM'))}
ms={l.split()[0]:int(l.split()[1])//1048576 for l in open('/sys/fs/cgroup/memory.stat')}
print(json.dumps({'mode':'$NAME','gen_tps':round(t['predicted_per_second'],1),'prefill_tps':round(t['prompt_per_second'],1),'anon_mb':st['RssAnon'],'file_mb':st['RssFile'],'cgroup_anon_mb':ms['anon'],'cgroup_file_mb':ms['file'],'peak_mb':int(open('/sys/fs/cgroup/memory.peak').read())//1048576}))
\" \"\$T\"")
  [ $first = 1 ] || echo "," >> results/08_loadmodes.json; first=0
  echo "$J" >> results/08_loadmodes.json
done
echo "]" >> results/08_loadmodes.json
echo captured
