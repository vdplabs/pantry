from __future__ import annotations

"""Remote catalog updating and synchronization."""

import base64
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from pantry.schemas import PackageManifest
from pantry.store import PackageStore

logger = logging.getLogger("pantry.catalog_sync")

DEFAULT_CATALOG_INDEX_URL = (
    "https://raw.githubusercontent.com/vdplabs/pantry/main/catalog/index.json"
)


class CatalogSyncError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def get_catalog_url(override: str | None = None) -> str:
    return (
        override
        or os.environ.get("PANTRY_CATALOG_URL")
        or DEFAULT_CATALOG_INDEX_URL
    )


def _nacl_available() -> bool:
    try:
        import nacl.signing  # noqa: F401

        return True
    except ImportError:
        return False


def _decode_sig(sig_text: str) -> bytes:
    text = sig_text.strip()
    for decoder in (
        lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)),
        lambda s: base64.b64decode(s + "=" * (-len(s) % 4)),
        bytes.fromhex,
    ):
        try:
            out = decoder(text)
            if len(out) == 64:
                return out
        except Exception:  # noqa: BLE001
            continue
    raise CatalogSyncError("catalog signature must be 64-byte Ed25519 (base64url or hex)")


def _load_pubkey(path: Path) -> bytes:
    raw = path.read_bytes().strip()
    if len(raw) == 32:
        return raw
    text = raw.decode("utf-8", errors="ignore").strip()
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("-----")]
    body = "".join(lines) if lines else text
    for decoder in (
        lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)),
        lambda s: base64.b64decode(s + "=" * (-len(s) % 4)),
        bytes.fromhex,
    ):
        try:
            out = decoder(body)
            if len(out) == 32:
                return out
            if len(out) > 32:
                return out[-32:]
        except Exception:  # noqa: BLE001
            continue
    raise CatalogSyncError(f"cannot parse catalog trust key: {path}")


def verify_catalog_bytes(doc_bytes: bytes, sig_text: str, pubkey: bytes | Path) -> bool:
    if not _nacl_available():
        return False
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey

    key = _load_pubkey(pubkey) if isinstance(pubkey, Path) else pubkey
    try:
        VerifyKey(key).verify(doc_bytes, _decode_sig(sig_text))
        return True
    except (BadSignatureError, Exception):  # noqa: BLE001
        return False


def catalog_verify_required() -> bool:
    return os.environ.get("PANTRY_CATALOG_VERIFY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def fetch_catalog_index(
    url: str | None = None,
    timeout: float = 10.0,
    *,
    verify: bool | None = None,
    trust_pubkey: Path | None = None,
) -> list[dict[str, Any]]:
    target = get_catalog_url(url)
    try:
        r = httpx.get(target, timeout=timeout)
        r.raise_for_status()
        raw = r.content
        data = r.json()
    except Exception as e:
        raise CatalogSyncError(f"Failed to fetch catalog from {target}: {e}") from e

    want_verify = catalog_verify_required() if verify is None else verify
    if want_verify:
        if not _nacl_available():
            raise CatalogSyncError(
                "catalog signature verification requires PyNaCl "
                "(pip install 'pantry[governance]')"
            )
        sig_url = target + ".sig" if not target.endswith(".sig") else target
        # Prefer sibling .sig next to index.json
        if target.endswith("index.json"):
            sig_url = target[: -len("index.json")] + "index.json.sig"
        try:
            sig_r = httpx.get(sig_url, timeout=timeout)
            sig_r.raise_for_status()
            sig_text = sig_r.text
        except Exception as e:
            raise CatalogSyncError(f"Failed to fetch catalog signature from {sig_url}: {e}") from e

        pub = trust_pubkey
        if pub is None:
            env_pub = os.environ.get("PANTRY_CATALOG_PUBKEY", "").strip()
            if env_pub:
                pub = Path(env_pub).expanduser()
            else:
                from pantry.config import default_home

                candidate = default_home() / "policy" / "trust" / "catalog.pub"
                if candidate.is_file():
                    pub = candidate
        if pub is None or not Path(pub).is_file():
            raise CatalogSyncError(
                "catalog verify enabled but no trust pubkey "
                "(set PANTRY_CATALOG_PUBKEY or place policy/trust/catalog.pub)"
            )
        # Prefer exact downloaded bytes; fall back to canonical JSON.
        if not verify_catalog_bytes(raw, sig_text, Path(pub)):
            canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if not verify_catalog_bytes(canonical, sig_text, Path(pub)):
                raise CatalogSyncError(f"catalog signature verification failed for {target}")
        logger.info("catalog signature ok (%s)", hashlib.sha256(raw).hexdigest()[:16])

    if isinstance(data, list):
        return data
    if isinstance(data, dict) and "packages" in data:
        return data["packages"]
    raise CatalogSyncError(f"Unexpected catalog format from {target}")


def update_catalog_from_index(
    store: PackageStore,
    packages_data: list[dict[str, Any]],
) -> dict[str, Any]:
    existing_ids = {p.id for p in store.list_manifests()}
    installed: list[str] = []
    updated: list[str] = []

    for item in packages_data:
        try:
            manifest = PackageManifest.model_validate(item)
            is_new = manifest.id not in existing_ids
            store.write_manifest(manifest)
            if is_new:
                installed.append(manifest.id)
            else:
                updated.append(manifest.id)
        except Exception:  # noqa: BLE001, S112
            continue

    return {
        "installed": installed,
        "updated": updated,
        "total_catalog": len(store.list_manifests()),
    }


def sync_remote_catalog(
    store: PackageStore,
    url: str | None = None,
    timeout: float = 10.0,
    *,
    verify: bool | None = None,
    trust_pubkey: Path | None = None,
) -> dict[str, Any]:
    packages_data = fetch_catalog_index(
        url, timeout=timeout, verify=verify, trust_pubkey=trust_pubkey
    )
    result = update_catalog_from_index(store, packages_data)
    result["verified"] = bool(verify if verify is not None else catalog_verify_required())
    return result


def sign_catalog_bytes(doc_bytes: bytes, seed_or_private: bytes) -> str:
    """Test/tooling helper: Ed25519 detached signature as base64url."""
    if not _nacl_available():
        raise RuntimeError("PyNaCl required to sign catalogs")
    from nacl.signing import SigningKey

    if len(seed_or_private) == 32:
        sk = SigningKey(seed_or_private)
    elif len(seed_or_private) == 64:
        sk = SigningKey(seed_or_private[:32])
    else:
        raise ValueError("private key must be 32-byte seed")
    sig = sk.sign(doc_bytes).signature
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
