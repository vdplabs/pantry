# Documentation

| Doc | Contents |
| --- | --- |
| [Patent Claims](Patent-Claims.md) | Technical mapping of U.S. Provisional Patent # 64/148,883 (FIG. 2 resolve flow, CAS deduplication, and zero-retention execution) |
| [Architecture](Architecture.md) | Cross-platform architecture (macOS Apple Silicon & Linux NVIDIA), store, resolve, runtimes, scheduling, auth, UDS, MCP, fleet, query router |
| [Governance](Governance.md) | Signed allowlists of package content hashes (fail-open by default; strict / require modes) |
| [Audit](Audit.md) | Metadata-only audit trail + SIEM shipping (never prompts/completions; Claim 3) |
| [API](API.md) | HTTP endpoints, API key auth, query router (`chat-auto`), fleet pool, MCP stdio proxy, policy/audit, UDS |
| [System Monitor](SystemMonitor.md) | Dashboard (`/dashboard`): monitor, playground (`chat-auto`), Fleet tab, API key UI, Help |
| [Packages](Packages.md) | Manifest fields, quality tiers, pull / library layout, MLX / CUDA runtimes |
| [Modalities](Modalities.md) | text / embed / stt / image_gen / music / video / vision / rerank / governance |
| [Memory](Memory.md) | Multi-backend memory watchdog (Apple Silicon Unified Memory + NVIDIA CUDA VRAM), cache caps, dynamic KV cache |
| [Integration](Integration.md) | Client integration guide, workflow walkthrough, and all endpoints |
| [Install](Install.md) | pip / uv / Homebrew (optional, may lag) installation on macOS and Linux (NVIDIA CUDA) |
| [Speculative](Speculative.md) | Curated draft/target speculative decoding and roofline acceleration model |
| [Launchd](Launchd.md) | Optional login LaunchAgent daemon for macOS |
