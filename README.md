# VAANI: an on-device VehicleGPT

Tata Elxsi TELIPORT Season 4, Case Study 5, Round 2.
Team Epsilon, Institute of Engineering and Management, Kolkata: Sneha Kar, Aheli Bhaumik.

VAANI answers questions about a vehicle from that vehicle's own data, on a 2-core / 2 GB ARM64
target with no network. The language model writes a typed query plan; deterministic code computes
every number. If the model rephrases an answer, a guard rejects it unless every number survives.

![Service view: what happened before the battery overheating warning](screenshots/ui_engineer.png)

## Results

Measured in an ARM64 Linux container pinned to 2 cores, 2 GB hard memory limit, no swap,
`--network none`. 122 questions, scored against the simulator's own answer key (`truth.json`).

| profile | answers correct | common questions, p95 | new wording, p50 / p95 | decode | peak memory |
|---|---|---|---|---|---|
| Pi 5-class, Qwen2.5-1.5B | **96.7%** | **26 ms** | 3.8 s / 4.8 s | 7.9 tok/s | **1507 MB** |
| 2 full-speed cores, Qwen2.5-1.5B | 96.7% | 24 ms | 1.5 s / 2.0 s | 19.7 tok/s | 1579 MB |
| Pi 5-class, Qwen2.5-0.5B | 63.1% | 56 ms | 1.8 s / 2.2 s | 17.2 tok/s | 832 MB |

- "Common questions" (Tier 0) never touch the language model. All five case-study questions take this path.
- "New wording" (Tier 1) is planned by the on-device model under a JSON-schema grammar.
- Peak memory is the whole container, including the model in page cache.
- The 0.5B model is faster but loses most never-seen phrasings (3.6% vs 89.3%), so the 1.5B is the default.
- Per-question results and every miss are in [`results/`](results/).

Also measured:
- **History:** 6 weeks at 1 Hz is 265,283 rows and 20.8 MB on flash, ingested in 10 s.
- **Live ingest:** 57,331 CAN frames, with frame-to-normaliser latency p50 0.12 ms and p99 0.52 ms.
- **Safety wall:** diagnostic reads pass. Clear, write, routine and reset requests, and any CAN
  transmit, are refused before they reach the bus.

## How it answers

```
vehicle buses ──► safety wall ──► normalise (one clock, 1 Hz min/mean/max, events) ──► DuckDB + SQLite FTS5
                                                                                           │
question ─► slot parser ─► router (MiniLM int8) ─► Tier 0: template plan ──┐               │
                                     └─ unsure ─► Tier 1: Qwen2.5 plan ────┴─► engine (SQL) ─► narrator ─► answer
```

1. **Parse:** a deterministic parser extracts time window, signal, aggregation and event type.
2. **Route:** MiniLM-L6 int8 matches known intents in about 2 ms.
3. **Plan:** otherwise Qwen2.5-1.5B (llama.cpp) fills a JSON schema `{op, signal, event_type}`; it cannot emit SQL or numbers.
4. **Compute:** parameterised SQL over the local store covers trends, z-scores against the car's own
   14-day baseline, causal walks before an event, trips, charging and full-text log search.
5. **Say it:** template text that cites trip and event IDs. The service view shows plan, SQL, facts and evidence.

## Run it

Needs Docker on an ARM64 host (Apple silicon, Raspberry Pi 5 with a 64-bit OS, Graviton).

```bash
bash scripts/fetch_models.sh            # models into models/, SHA-256 checked (--all adds the 0.5B)
docker build -t vaani:r2 .

LIM="--cpuset-cpus=0,1 --memory=2g --memory-swap=2g"
VOL="-v $PWD/data:/data -v $PWD/models:/opt/vaani/models:ro -v $PWD/results:/opt/vaani/results"

docker run --rm $LIM $VOL vaani:r2 backfill                       # 6 weeks of history, ~10 s
docker run --rm $LIM $VOL --network none vaani:r2 ask "Why has my driving range reduced over the last two weeks?"
docker run --rm $LIM $VOL -p 127.0.0.1:8000:8000 vaani:r2 serve    # UI at http://localhost:8000
docker run --rm $LIM $VOL --network none vaani:r2 safety           # safety-wall demo
docker run --rm $LIM $VOL vaani:r2 live --speed 30                 # stream today's drive over the buses
bash scripts/run_benchmarks.sh                                    # the three evaluation profiles
bash scripts/capture_evidence.sh                                  # live, safety and example logs
```

`live` writes today's trip into the data folder; `capture_evidence.sh` runs it on a copy
(`.live-data/`) so the evaluation data stays as built.

On a Raspberry Pi with a CAN-FD HAT, set `VAANI_CAN=socketcan VAANI_CAN_IF=can0` and run the
container with `--network host` so it can see `can0`.

![Driver view](screenshots/ui_driver.png)

## What is real and what is emulated

The prototype runs where no vehicle exists, so the following parts are stand-ins:

- **Vehicle:** a physics-lite EV simulator drives 6 weeks (30 Oct – 10 Dec 2026) with injected
  faults: a cold snap, coolant-pump wear, a battery over-temperature during DC fast charging, and
  ADAS disengagements in rain. It writes its own answer key, which VAANI never reads.
- **CAN / CAN-FD:** DBC-encoded frames (`vaani/sim/vaani_ev.dbc`) travel over a cannelloni-style UDP
  tunnel instead of SocketCAN.
- **SOME/IP, VHAL, QNX slog2:** the emulator produces these packets, property events and log lines
  instead of real vsomeip, Android or QNX nodes.
- **UDS:** requests go over CAN-FD ISO-TP to an emulated ECU.
- **Pi 5-class profile:** a CPU quota (`--cpus=0.8`) set near the ~10 tok/s published for this
  model on a Pi 5. We measure 7.9 tok/s, so the profile is slightly pessimistic.
- **Designed, not built:** camera keyframes, disk encryption, dm-verity and the hypervisor partition.

## Layout

| path | what |
|---|---|
| `vaani/sim/` | EV model, 6-week scenario with injected faults, DBC, bus emulator, emulated diagnostic ECU |
| `vaani/ingest/` | CAN/CAN-FD, SOME/IP, VHAL and slog2 listeners, vehicle clock, normaliser, read-only UDS gateway, backfill |
| `vaani/store.py` | DuckDB 1 Hz signals and trips, SQLite FTS5 events, 8-week retention |
| `vaani/brain/` | slot parser, router, SLM planner, engine, narrator and guard, pipeline |
| `vaani/api/` | local HTTP server and the driver / service UI |
| `eval/` | question builder (gold answers from the simulator) and scorer |
| `results/` | every log and JSON the numbers above come from |
| `screenshots/` | terminal shots rendered from the logs in `results/`, and live captures of the UI |

## Third-party components

| component | licence |
|---|---|
| llama.cpp | MIT |
| Qwen2.5 weights | Apache-2.0 |
| all-MiniLM-L6-v2 | Apache-2.0 |
| ONNX Runtime | MIT |
| DuckDB | MIT |
| SQLite | public domain |
| cantools | MIT |
| python-can | LGPL-3.0 |
