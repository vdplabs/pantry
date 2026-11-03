# Governance packs & signed-hash policy

Enterprise operators can ship a **governance pack** that delivers a signed allowlist of approved package **content hashes**. When activated, Pantry enforces that allowlist on resolve, pull, load, and CAS materialize.

## Defaults

- **Fail-open** when no valid active policy is present (OSS behavior unchanged).
- Identity is by **content hash** (recipe root digest and/or blob digests), never by name alone.
- Optional extra: `pip install 'pantry[governance]'` (PyNaCl). If a policy file exists but PyNaCl is missing, Pantry logs a warning and stays fail-open unless `PANTRY_POLICY_STRICT=1`.
- `PANTRY_POLICY_STRICT=1` — tampered/unverifiable active policy is a hard error (no fail-open).
- `PANTRY_POLICY_REQUIRE=1` — refuse model resolve/pull/load until a verified policy is active (fail-closed host).

## Pack layout

Under `catalog/<id>/` (seeded into `PANTRY_HOME/packages/<id>/`):

```
manifest.json          # role: "governance", modalities: ["governance"], listable: false
policy/policy.json     # canonical JSON (stable key order recommended)
policy/policy.json.sig # Ed25519 detached signature (base64url, no padding)
trust/ed25519.pub      # issuer public key (base64url or hex, 32 bytes)
README.md              # optional
```

Example policy document:

```json
{
  "version": 1,
  "issuer": "acme-corp",
  "issued_at": "2026-10-16T00:00:00Z",
  "expires_at": null,
  "mode": "allowlist",
  "packages": [
    {
      "package_id": "vdplabs.demo-chat.compact.v1",
      "family": "demo",
      "version": "compact.v1",
      "recipe_sha256": "<hex of PackageRecipe.content_digest()>",
      "blob_sha256": []
    }
  ]
}
```

Signature covers the exact UTF-8 bytes of `policy.json`. Activate copies policy + signature + pubkey into `PANTRY_HOME/policy/` as `active.policy.json`, `active.policy.json.sig`, and `trust/ed25519.pub`.

## CLI

```bash
pantry policy status
pantry policy activate vdplabs.acme-governance.standard.v1
pantry policy verify
pantry policy deactivate
```

## HTTP

- `GET /v1/policy` — status, allowlist summary, session deny count
- `POST /v1/policy/activate` — body `{"package_id": "..."}`
- `POST /v1/policy/deactivate`

Denied actions return **403** with:

```json
{
  "detail": {
    "type": "policy_denied",
    "message": "...",
    "package_id": "..."
  }
}
```

## Enforcement rules

When a verified policy is active:

1. Package must appear on the allowlist by exact `package_id`.
2. Policy entry must include `recipe_sha256` and/or `blob_sha256` (name alone is rejected).
3. If a local recipe (or caller-supplied digest) exists, it must match `recipe_sha256`.
4. If the policy lists blob digests and the manifest declares blobs, every blob sha must be ⊆ the allowlisted set.
5. Governance packs themselves are not gated by the model allowlist.

## Sample catalog pack

`catalog/vdplabs.acme-governance.standard.v1` is a demo governance pack allowing the echo demo chat packages. After `pantry init`:

```bash
pip install 'pantry[governance]'
pantry policy activate vdplabs.acme-governance.standard.v1
pantry policy status
```

## Audit trail

Policy allow/deny decisions are written to the metadata-only audit log (never prompts or completions). See [Audit.md](Audit.md).
