# Documentation

| Doc | Contents |
| --- | --- |
| [Patent Claims](Patent-Claims.md) | Technical mapping of U.S. Provisional Patent # 64/148,883 (FIG. 2 resolve flow, CAS deduplication, and zero-retention execution) |
| [Architecture](Architecture.md) | Cross-platform architecture (macOS Apple Silicon & Linux NVIDIA DGX), store, resolve, runtimes, scheduling |
| [Governance](Governance.md) | Signed allowlists of package content hashes (fail-open by default) |
| [Audit](Audit.md) | Metadata-only audit trail + SIEM shipping (never prompts/completions) |
| [Governance](Governance.md) | Signed governance packs and content-hash allowlists |
| [Audit](Audit.md) | Metadata-only audit trail (who/what/when/policy) — never prompts or completions |
| [Governance](Governance.md) | Signed allowlists of package content hashes (governance packs) |
| [Audit](Audit.md) | Metadata-only audit trail (who/model/when/policy — never prompts or completions) |
| [Governance](Governance.md) | Signed allowlists of package content hashes (fail-open when inactive) |
| [Audit](Audit.md) | Metadata-only audit trail + SIEM shipping (never prompts/completions; Claim 3) |
| [System Monitor](SystemMonitor.md) | Real-time Web System Monitor dashboard (`/dashboard`), gauges, 1-click unload, and telemetry API |
| [Packages](Packages.md) | Manifest fields, quality tiers, pull / library layout, MLX / CUDA runtimes |
| [Modalities](Modalities.md) | text / image_gen / music (+ planned), resolve rules, scaffolds |
| [Memory](Memory.md) | Multi-backend memory watchdog (Apple Silicon Unified Memory + NVIDIA CUDA VRAM), cache caps, dynamic KV cache |
| [API](API.md) | HTTP endpoints, Web System Monitor, and CLI surface |
| [Integration](Integration.md) | Client integration guide, workflow walkthrough, and all endpoints |
| [Install](Install.md) | pip / uv / Homebrew installation on macOS and Linux (NVIDIA CUDA) |
| [Speculative](Speculative.md) | Curated draft/target speculative decoding and roofline acceleration model |
| [Launchd](Launchd.md) | Optional login LaunchAgent daemon for macOS |

