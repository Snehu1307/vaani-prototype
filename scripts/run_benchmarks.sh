#!/bin/bash
# Runs the evaluation in three hardware profiles. All runs: ARM64 Linux container, no network,
# pinned to 2 cores, 2 GB RAM hard limit (no swap).
#   arm64-2core : 2 Apple-silicon cores at full speed (upper bound, vehicle-HPC core class)
#   pi5class    : same 2 cores throttled to 0.8 CPU, set near the ~10 tok/s published for
#                 Qwen2.5-1.5B on a Raspberry Pi 5 with llama.cpp (we measure 7.9: slightly pessimistic)
cd "$(dirname "$0")/.."
RUN=(docker run --rm --network none --cpuset-cpus=0,1 --memory=2g --memory-swap=2g
     -v "$PWD/data:/data" -v "$PWD/models:/opt/vaani/models:ro" -v "$PWD/results:/opt/vaani/results")
"${RUN[@]}" vaani:r2 eval --label arm64-2core-qwen1.5b > results/02_eval_arm64-2core-qwen1.5b.log 2>&1
"${RUN[@]}" --cpus=0.8 vaani:r2 eval --label pi5class-qwen1.5b > results/03_eval_pi5class-qwen1.5b.log 2>&1
"${RUN[@]}" --cpus=0.8 -e VAANI_SLM=/opt/vaani/models/qwen2.5-0.5b-instruct-q4_k_m.gguf \
    vaani:r2 eval --label pi5class-qwen0.5b > results/04_eval_pi5class-qwen0.5b.log 2>&1
echo done
