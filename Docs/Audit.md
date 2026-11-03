# Audit trail (metadata only)

Enterprise audit logging for pull, load, unload, capability resolve, inference, and policy decisions — **without retaining prompts or completions**.

This is the operational companion to [Governance](Governance.md) and provisional patent **Claim 3** (zero-retention privacy + hardware isolation): audit records **who / what model / when / resolve outcome / policy decision**, never user content.

## What is recorded

| Field | Example | Notes |
|-------|---------|--------|
| `ts` | ISO-8601 UTC | When |
| `actor` | OS user or `X-Pantry-Actor` | Who (no auth tokens stored) |
| `client` | `127.0.0.1` | Peer host if known |
| `action` | `pull` / `load` / `unload` / `resolve` / `inference` / `policy` | What happened |
| `package_id` / `model` | package id or requested model string | Which model |
| `policy` | `inactive` / `allow` / `deny` | Governance decision |
| `resolve` | modality, quality, chosen package_id | Capability-resolution outcome (no prompts) |
| `tokens_in` / `tokens_out` | integers | Counts only |
| `recipe_sha256` | hex digest | Best-effort package content identity |
| `policy_issuer` / `policy_version` | string / int | Active governance policy identity |
| `status` / `duration_ms` / `outcome` | HTTP-ish metadata | Success / denied / error |

**Never recorded:** prompts, messages, completions, images, audio, embeddings, KV-cache, request/response bodies.

Defense in depth: `sanitize_audit_payload()` strips a denylist of content-bearing keys before append and before SIEM ship.

## Local append-only log

```
$PANTRY_HOME/audit/events.jsonl
```

Each line is one JSON object. The file is opened append-only and flushed (best-effort `fsync`). Operators may ship or rotate the file externally; Pantry does not rewrite historical lines.

## SIEM shipping

| `PANTRY_AUDIT_SIEM` | Behavior |
|---------------------|----------|
| `off` (default) | Local JSONL only |
| `syslog` | Also emit via syslog (`PANTRY_AUDIT_SYSLOG` = `/dev/log` or `host:port`) |
| `json` | Also append to `PANTRY_AUDIT_SIEM_PATH` (default `$PANTRY_HOME/audit/siem.jsonl`, or `-` for stdout) |

Disable entirely with `PANTRY_AUDIT=0`.

Optional actor override: header `X-Pantry-Actor` or env `PANTRY_AUDIT_ACTOR`.

## CLI

```bash
pantry audit status
pantry audit tail -n 50
pantry audit export --out /tmp/pantry-audit.jsonl
```

## HTTP

`GET /v1/audit?limit=50` — status + recent events (metadata only).

## Code

- Writer: [`src/pantry/audit.py`](../src/pantry/audit.py)
- Inference hook: `RequestLogTracker.record_request` (token counts, never text)
- Policy deny: `assert_package_allowed(..., audit=True)`
- Resolve / pull / load / unload: explicit `audit.emit` in the server
