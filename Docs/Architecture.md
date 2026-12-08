# Architecture

pantry is a user-installed **CLI + localhost daemon** providing local and cluster AI execution. Apps do not embed the model library; they call the host.

```
┌──────────┐  ┌──────────┐  ┌──────────┐
│ App A    │  │ App B    │  │ CLI/curl │
└────┬─────┘  └────┬─────┘  └────┬─────┘
     │  OpenAI-compatible HTTP (localhost or LAN)
     └─────────────┼─────────────┘
                   ▼
         ┌─────────────────┐
         │  pantry serve   │
         │  resolve · pull │
         │  complete/stream│
         └────────┬────────┘
    ┌─────────────┼──────────────┬──────────────────┐
    ▼             ▼              ▼                  ▼
 Package       Runtime        Scheduler          Telemetry &
 store (CAS)   (MLX / CUDA)   (interactive/batch) Web Dashboard
```

## Components

| Component | Role |
| --- | --- |
| **Package store (CAS)** | Content-Addressed Storage under `PANTRY_DATA/cas/` with SHA-256 chunking, tensor deduplication, and APFS clonefile extent sharing (Patent Claim 2 & RFC-0006) |
| **Resolve (Patent FIG. 2)** | Multi-constraint capability resolution: maps modality, RAM budget, quality tier, and task intent to concrete package and speculative execution plan (Patent Claim 1 & FIG. 2). See [Patent Claims Specification](Patent-Claims.md). |
| **Hardware detector** | Discovers Apple Silicon M-series or NVIDIA DGX/CUDA GPUs; maps memory bandwidth and computes roofline throughput |
| **Runtime hub** | Dynamically routes packages to `mlx` (Apple Silicon Metal) or `cuda` (NVIDIA GPUs / PyTorch / Transformers) |
| **Template layer** | Host applies chat templates and strips stop tokens |
| **HTTP server** | OpenAI-compatible chat/images/audio/transcriptions plus `/v1/resolve`, `/v1/memory`, and `/v1/monitor/stats` |
| **Telemetry & Dashboard** | Thread-safe token metrics tracker, system load aggregator, and responsive Web System Monitor (`/dashboard`) |
| **CLI** | `init`, `pull`, `resolve`, `list`, `serve` (+ menu bar on Mac), `dashboard`, `status` |
| **Memory watchdog** | Multi-backend cache manager: soft Metal limits on macOS, CUDA VRAM tracking on Linux, and cross-backend cache clearing |

## Cross-Platform Execution

Pantry is architected to run seamlessly across:
1. **Apple Silicon macOS**: Native unified memory architecture using `mlx` and `mlx-lm` with Metal acceleration.
2. **NVIDIA DGX / Linux / CUDA**: High-performance GPU servers and workstations using PyTorch, Hugging Face `transformers`, `accelerate`, and NVML (`pynvml`).
3. **Generic Linux / CPU**: Headless fallback environments using standard host memory and CPU inference.

### Hardware-Aware Roofline Throughput Model
To fulfill Patent Claim 1 and evaluate speculative decoding acceleration, Pantry interrogates the host memory bus:

$$\text{Tokens/Sec} = \left(\frac{\text{Bandwidth}_{\text{GB/s}}}{\text{Model Size}_{\text{GB}}}\right) \times 0.55$$

The embedded hardware lookup table covers:
* **Apple Silicon**: M1–M4 Base (68–150 GB/s), Pro (150–200 GB/s), Max (300–400 GB/s), Ultra (800 GB/s).
* **NVIDIA Accelerators**: B200 (8,000 GB/s), H200 (4,800 GB/s), GH200 (4,000 GB/s), H100 SXM (3,350 GB/s), H100 PCIe (2,000 GB/s), A100 SXM (2,039 GB/s), A100 PCIe (1,555 GB/s), RTX 4090 (1,008 GB/s), L40S, RTX 3090, V100, T4.

## Process model

- **Install**: Prefer `pip` / `uv` (`.[mac]` or `.[cuda]`). An optional Homebrew formula may exist under `vdplabs/homebrew-tap` but often lags releases — see [Install.md](Install.md).
- **Daemon**: `pantry serve` binds `127.0.0.1` by default (port `18787`). Managed at login via `pantry service install` on macOS.
- **Library root**: metadata in `~/Library/Application Support/VDPPantry/` on macOS or `~/.local/share/VDPPantry/` on Linux (`PANTRY_HOME`); heavy blobs/weights in `PANTRY_DATA` / `PANTRY_BLOBS` when set (else same as home).
- **IPC**: localhost HTTP plus an optional Unix domain socket (`$PANTRY_HOME/pantry.sock`; disable with `--socket none`).

## Resolve and semantics

If a client uses **capability resolve** (or soft aliases like `chat-compact`), the host **must**:

1. Select a package that matches modality, RAM, tier, task intent, and optional `template_family` / `tool_protocol`.
2. Interrogate hardware DRAM/VRAM headroom to calculate dynamic memory ceiling.
3. Validate composite footprint if speculative execution is requested. If budget is constrained, trigger automated fallback (disable speculative or downgrade tier).
4. Apply that package’s chat template itself.
5. Strip model-specific stop / special tokens before the client sees output.

Pinned package ids may still be used for power users. The host will **not** silently swap template families.

Preference order when several packages match: non-demo/real runtime → weights ready → listable → lower comfortable RAM → higher eval score.

## Runtimes

| Runtime | When |
| --- | --- |
| `echo` | Deterministic chat demo / tests (hidden from `/v1/models` by default) |
| `echo_embed` | Deterministic vector embedding scaffold for `/v1/embeddings` |
| `echo_image` | Deterministic PNG scaffold for `/v1/images/generations` |
| `echo_music` | Deterministic WAV scaffold for `/v1/audio/generations` |
| `mlx` | Apple Silicon chat & embeddings via `mlx-lm` after `pantry pull` |
| `cuda` | NVIDIA GPU chat inference via PyTorch & Hugging Face `transformers` with `TextIteratorStreamer` |

Planner hooks exist for speculative draft packages and future adapters; chat inference supports exact token usage telemetry, OpenAI-compatible tool/function calling, and optional worker process isolation so unload can reclaim that worker's GPU allocations.

## Process model & Worker Isolation

- **Install**: Prefer `pip` / `uv`; Homebrew is optional and may lag (see [Install.md](Install.md)).
- **Daemon**: `pantry serve` binds `127.0.0.1` by default (port `18787`). Managed at login via `pantry service install`.
- **Worker Isolation**: Pass `--worker-isolation` to run MLX **and** CUDA model graph evaluation in a child process. Unloading all packages terminates that worker so the OS can reclaim GPU driver allocations; the host daemon stays up.

## Scheduling

Requests are serialized **per modality** (chat vs image vs video, etc.). Within a modality, waiters are ordered so `priority=interactive` acquires the slot before earlier `priority=batch` jobs. In-flight work is not preempted mid-generation; batch simply yields the next slot. See `src/pantry/scheduler.py`.

## Dual listeners

`pantry serve` binds TCP (`PANTRY_HOST`/`PANTRY_PORT`, default `127.0.0.1:18787`) and a Unix domain socket at `$PANTRY_HOME/pantry.sock` (disable with `--socket none`). CLI clients prefer the UDS when present.

## Security posture

- Bind to loopback by default (`127.0.0.1`), configurable via `--host` for LAN.
- Optional API auth: set `PANTRY_API_KEY` or `pantry serve --api-key …` to require `Authorization: Bearer` / `X-API-Key` on API routes (static UI + `/v1/health` stay open). Dashboard / pantry-app store the key locally; the menu bar and CLI read `PANTRY_API_KEY` from the environment.
- No arbitrary shell from packages.
- **Signed governance policy** (optional): activate an Ed25519-signed allowlist under `PANTRY_HOME/policy/`. Default **fail-open** when inactive; `PANTRY_POLICY_STRICT=1` treats bad signatures as hard failure; `PANTRY_POLICY_REQUIRE=1` refuses model ops until a verified policy is active. See [Governance.md](Governance.md).
- **Metadata-only audit trail**: `$PANTRY_HOME/audit/events.jsonl` records who / model / when / resolve / policy / recipe digest / policy version. Never prompts or completions. See [Audit.md](Audit.md).
- **Signed remote catalog** (optional): `pantry catalog sync --verify` checks `index.json.sig` with `PANTRY_CATALOG_PUBKEY` or `$PANTRY_HOME/policy/trust/catalog.pub`.
- **MCP** (optional): `pip install -e '.[mcp]'` (or `pantry[mcp]` after PyPI publishes the extra), then `pantry mcp` exposes resolve/chat/health/list_models over stdio. Details in [API.md](API.md#mcp-optional).
- **Fleet pool** (optional): opt-in LAN discovery (`--fleet` + shared key) and whole-request proxy routing — not layer sharding. Dashboard **Fleet** tab + `GET /v1/peers`. See [API.md](API.md#fleet-pool-optional).
- **Query router** (optional): `chat-auto` / `--router` classifies complexity then picks compact/standard/extreme before load. See [API.md](API.md#query-router-optional).
- **Worker isolation**: `--worker-isolation` runs MLX **and** CUDA chat engines in a subprocess so unload can reclaim GPU driver allocations.

