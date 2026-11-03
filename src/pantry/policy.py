"""Enterprise governance policy: signed allowlists of package content hashes.

Fail-open when no valid active policy is present (OSS default). When a verified
policy is active, resolve / pull / load / CAS materialize must only proceed for
packages whose recipe/blob digests appear on the allowlist — names alone are
never sufficient.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pantry.config import default_home
from pantry.schemas import PackageManifest

logger = logging.getLogger("pantry.policy")

ACTIVE_POLICY_NAME = "active.policy.json"
ACTIVE_SIG_NAME = "active.policy.json.sig"


class PolicyDenied(Exception):
    """Raised when an active policy forbids a package action."""

    def __init__(self, message: str, *, package_id: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.package_id = package_id


@dataclass
class PolicyPackageEntry:
    package_id: str
    family: str = ""
    version: str = ""
    recipe_sha256: str = ""
    blob_sha256: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PolicyPackageEntry:
        blobs = d.get("blob_sha256") or d.get("blobs") or []
        if not isinstance(blobs, list):
            blobs = []
        return cls(
            package_id=str(d.get("package_id") or "").strip(),
            family=str(d.get("family") or "").strip(),
            version=str(d.get("version") or "").strip(),
            recipe_sha256=str(d.get("recipe_sha256") or "").strip().lower(),
            blob_sha256=[str(x).strip().lower() for x in blobs if str(x).strip()],
        )


@dataclass
class PolicyDocument:
    version: int
    issuer: str
    issued_at: str | None
    expires_at: str | None
    mode: str
    packages: list[PolicyPackageEntry]
    raw_bytes: bytes = b""

    @classmethod
    def from_bytes(cls, raw: bytes) -> PolicyDocument:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("policy root must be an object")
        pkgs_raw = data.get("packages") or []
        if not isinstance(pkgs_raw, list):
            raise ValueError("policy.packages must be a list")
        packages = [PolicyPackageEntry.from_dict(p) for p in pkgs_raw if isinstance(p, dict)]
        packages = [p for p in packages if p.package_id]
        return cls(
            version=int(data.get("version") or 1),
            issuer=str(data.get("issuer") or "").strip(),
            issued_at=data.get("issued_at"),
            expires_at=data.get("expires_at"),
            mode=str(data.get("mode") or "allowlist").strip().lower(),
            packages=packages,
            raw_bytes=raw,
        )

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if not self.expires_at:
            return False
        try:
            exp = datetime.fromisoformat(str(self.expires_at).replace("Z", "+00:00"))
        except ValueError:
            return True
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        return ref >= exp

    def entry_for(self, package_id: str) -> PolicyPackageEntry | None:
        key = package_id.strip()
        for p in self.packages:
            if p.package_id == key:
                return p
        return None


@dataclass
class PolicyStatus:
    active: bool
    issuer: str | None = None
    issued_at: str | None = None
    expires_at: str | None = None
    package_count: int = 0
    verified: bool = False
    reason: str | None = None
    deny_count: int = 0
    policy_path: str | None = None


_deny_lock = threading.Lock()
_deny_count = 0


def _bump_deny() -> None:
    global _deny_count
    with _deny_lock:
        _deny_count += 1


def deny_count() -> int:
    with _deny_lock:
        return _deny_count


def reset_deny_count() -> None:
    global _deny_count
    with _deny_lock:
        _deny_count = 0


def policy_dir(home: Path | None = None) -> Path:
    return (home or default_home()) / "policy"


def trust_dir(home: Path | None = None) -> Path:
    return policy_dir(home) / "trust"


def active_policy_path(home: Path | None = None) -> Path:
    return policy_dir(home) / ACTIVE_POLICY_NAME


def active_sig_path(home: Path | None = None) -> Path:
    return policy_dir(home) / ACTIVE_SIG_NAME


def policy_strict() -> bool:
    """Treat unverifiable/tampered policy as hard failure (no fail-open)."""
    return os.environ.get("PANTRY_POLICY_STRICT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def policy_require() -> bool:
    """Fail closed when no active verified policy is present.

    Set ``PANTRY_POLICY_REQUIRE=1`` so resolve/pull/load refuse all model packs
    until a signed governance policy is activated (OSS hardening for locked-down hosts).
    """
    return os.environ.get("PANTRY_POLICY_REQUIRE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _nacl_available() -> bool:
    try:
        import nacl.signing  # noqa: F401

        return True
    except ImportError:
        return False


def _decode_sig(sig_text: str | bytes) -> bytes:
    if isinstance(sig_text, bytes):
        raw = sig_text.strip()
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return raw
    else:
        text = sig_text.strip()
    # Prefer base64 / base64url; fall back to hex.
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
    raise ValueError("signature must be 64-byte Ed25519 (base64url or hex)")


def _load_pubkey(path: Path) -> bytes:
    raw = path.read_bytes().strip()
    # Accept raw 32-byte key, or base64/hex text, or OpenSSH-ish single line.
    if len(raw) == 32:
        return raw
    text = raw.decode("utf-8", errors="ignore").strip()
    # Strip PEM-like wrappers if present.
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
            # Some exports prepend a short header; take last 32 bytes if longer.
            if len(out) > 32:
                return out[-32:]
        except Exception:  # noqa: BLE001
            continue
    raise ValueError(f"cannot parse Ed25519 public key: {path}")


def verify_policy(doc_bytes: bytes, sig: bytes | str, pubkey: bytes | Path) -> bool:
    """Verify Ed25519 detached signature over exact policy document bytes."""
    if not _nacl_available():
        return False
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey

    if isinstance(pubkey, Path):
        key_bytes = _load_pubkey(pubkey)
    else:
        key_bytes = pubkey
        if len(key_bytes) != 32:
            raise ValueError("pubkey must be 32 bytes")
    sig_bytes = _decode_sig(sig)
    try:
        VerifyKey(key_bytes).verify(doc_bytes, sig_bytes)
        return True
    except BadSignatureError:
        return False
    except Exception:  # noqa: BLE001
        logger.exception("policy signature verification failed unexpectedly")
        return False


def _iter_pubkeys(home: Path) -> list[Path]:
    td = trust_dir(home)
    if not td.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(td.glob("*.pub")):
        if p.is_file():
            out.append(p)
    return out


def load_active_policy(home: Path | None = None) -> PolicyDocument | None:
    """Load and verify the active policy, or return None (fail-open)."""
    root = home or default_home()
    path = active_policy_path(root)
    sig_path = active_sig_path(root)
    if not path.is_file() or not sig_path.is_file():
        return None

    if not _nacl_available():
        msg = (
            "active policy present but PyNaCl is not installed "
            "(pip install 'pantry[governance]'); treating policy as inactive"
        )
        if policy_strict():
            raise PolicyDenied(msg)
        logger.warning(msg)
        return None

    try:
        doc_bytes = path.read_bytes()
        sig_raw = sig_path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("failed to read active policy: %s", e)
        return None

    keys = _iter_pubkeys(root)
    if not keys:
        msg = "active policy has no trust keys under policy/trust/"
        if policy_strict():
            raise PolicyDenied(msg)
        logger.warning("%s — fail-open", msg)
        return None

    verified = False
    for key_path in keys:
        try:
            if verify_policy(doc_bytes, sig_raw, key_path):
                verified = True
                break
        except Exception:  # noqa: BLE001
            continue
    if not verified:
        msg = "active policy signature verification failed"
        if policy_strict():
            raise PolicyDenied(msg)
        logger.warning("%s — fail-open", msg)
        return None

    try:
        doc = PolicyDocument.from_bytes(doc_bytes)
    except Exception as e:  # noqa: BLE001
        msg = f"active policy JSON invalid: {e}"
        if policy_strict():
            raise PolicyDenied(msg) from e
        logger.warning("%s — fail-open", msg)
        return None

    if doc.mode != "allowlist":
        msg = f"unsupported policy mode: {doc.mode}"
        if policy_strict():
            raise PolicyDenied(msg)
        logger.warning("%s — fail-open", msg)
        return None

    if doc.is_expired():
        msg = f"active policy expired ({doc.expires_at})"
        if policy_strict():
            raise PolicyDenied(msg)
        logger.warning("%s — fail-open", msg)
        return None

    return doc


def policy_status(home: Path | None = None) -> PolicyStatus:
    root = home or default_home()
    path = active_policy_path(root)
    if not path.is_file():
        return PolicyStatus(active=False, reason="no active policy", deny_count=deny_count())
    try:
        doc = load_active_policy(root)
    except PolicyDenied as e:
        return PolicyStatus(
            active=False,
            reason=e.message,
            deny_count=deny_count(),
            policy_path=str(path),
        )
    if doc is None:
        return PolicyStatus(
            active=False,
            reason="policy present but inactive (verify failed or missing dependency)",
            deny_count=deny_count(),
            policy_path=str(path),
        )
    return PolicyStatus(
        active=True,
        issuer=doc.issuer or None,
        issued_at=doc.issued_at,
        expires_at=doc.expires_at,
        package_count=len(doc.packages),
        verified=True,
        reason="ok",
        deny_count=deny_count(),
        policy_path=str(path),
    )


def assert_package_allowed(
    manifest: PackageManifest,
    *,
    recipe_sha256: str | None = None,
    blob_sha256s: list[str] | None = None,
    home: Path | None = None,
    store: Any = None,
    audit: bool = True,
) -> None:
    """Raise PolicyDenied if an active policy forbids this package.

    When no valid policy is active, returns immediately (fail-open).
    Soft filters (resolve candidate pruning) should pass ``audit=False`` to avoid
    one deny event per skipped candidate; the outer resolve/pull/load emits once.
    """
    from pantry.audit import emit as audit_emit
    from pantry.audit import set_policy_decision

    # Governance packs themselves are never gated by model allowlists.
    mods = {m.lower() for m in (manifest.modalities or [])}
    if (manifest.role or "").lower() == "governance" or "governance" in mods:
        set_policy_decision("inactive")
        return

    doc = load_active_policy(home)
    if doc is None:
        if policy_require():
            set_policy_decision("deny")
            msg = (
                f"package {manifest.id} blocked: PANTRY_POLICY_REQUIRE=1 but no "
                "verified active governance policy"
            )
            if audit:
                try:
                    audit_emit(
                        "policy",
                        outcome="denied",
                        package_id=manifest.id,
                        model=manifest.id,
                        policy="deny",
                        status=403,
                        detail=msg,
                        home=home if isinstance(home, Path) else None,
                    )
                except Exception:  # noqa: BLE001
                    pass
            _bump_deny()
            raise PolicyDenied(msg, package_id=manifest.id)
        set_policy_decision("inactive")
        return

    def _deny(message: str) -> None:
        _bump_deny()
        set_policy_decision("deny")
        if audit:
            try:
                audit_emit(
                    "policy",
                    outcome="denied",
                    package_id=manifest.id,
                    model=manifest.id,
                    policy="deny",
                    status=403,
                    detail=message,
                    home=home if isinstance(home, Path) else None,
                )
            except Exception:  # noqa: BLE001
                pass
        raise PolicyDenied(message, package_id=manifest.id)

    entry = doc.entry_for(manifest.id)
    if entry is None:
        _deny(f"package {manifest.id} is not on the active governance allowlist")
        return  # pragma: no cover

    # Policy entries must carry at least one content hash (name alone is never enough).
    if not entry.recipe_sha256 and not entry.blob_sha256:
        _deny(f"policy entry for {manifest.id} has no recipe_sha256 or blob_sha256")
        return  # pragma: no cover

    # Resolve recipe digest if caller did not supply one.
    digest = (recipe_sha256 or "").strip().lower()
    if not digest and store is not None:
        try:
            recipe = store.load_recipe(manifest.id)
            if recipe is not None:
                digest = recipe.content_digest()
        except Exception:  # noqa: BLE001
            digest = ""

    # Require recipe_sha256 match when a recipe digest is available (local recipe or caller).
    # Pre-pull / no-recipe packages may still pass if the allowlist entry exists with hashes;
    # materialize/load re-checks once a recipe is present.
    if entry.recipe_sha256 and digest and digest != entry.recipe_sha256:
        _deny(
            f"package {manifest.id} recipe digest mismatch "
            f"(have {digest}, policy wants {entry.recipe_sha256})"
        )
        return  # pragma: no cover

    # Blob allowlist: every declared blob must be approved.
    have_blobs = blob_sha256s
    if have_blobs is None:
        have_blobs = [b.sha256.lower() for b in (manifest.blobs or []) if b.sha256]
    if entry.blob_sha256 and have_blobs:
        allowed = set(entry.blob_sha256)
        for b in have_blobs:
            if b.lower() not in allowed:
                _deny(
                    f"package {manifest.id} blob {b} is not on the governance allowlist"
                )
                return  # pragma: no cover

    set_policy_decision("allow")


def package_allowed(
    manifest: PackageManifest,
    *,
    recipe_sha256: str | None = None,
    home: Path | None = None,
    store: Any = None,
) -> bool:
    try:
        assert_package_allowed(
            manifest,
            recipe_sha256=recipe_sha256,
            home=home,
            store=store,
            audit=False,
        )
        return True
    except PolicyDenied:
        return False


def deactivate_policy(home: Path | None = None) -> None:
    root = home or default_home()
    for p in (active_policy_path(root), active_sig_path(root)):
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def activate_from_governance_pack(
    store: Any,
    package_id: str,
    *,
    home: Path | None = None,
) -> PolicyStatus:
    """Copy policy+sig+pubkey from a governance pack into PANTRY_HOME/policy/."""
    root = home or default_home()
    man = store.load_manifest(package_id)
    if man is None:
        raise PolicyDenied(f"unknown package: {package_id}", package_id=package_id)

    mods = {m.lower() for m in (man.modalities or [])}
    if (man.role or "").lower() != "governance" and "governance" not in mods:
        raise PolicyDenied(
            f"package {package_id} is not a governance pack "
            "(role/modalities must include governance)",
            package_id=package_id,
        )

    pack_dir = store.packages / man.id
    policy_src = pack_dir / "policy" / "policy.json"
    sig_src = pack_dir / "policy" / "policy.json.sig"
    pub_src = pack_dir / "trust" / "ed25519.pub"
    if not policy_src.is_file() or not sig_src.is_file():
        raise PolicyDenied(
            f"governance pack {package_id} missing policy/policy.json[.sig]",
            package_id=package_id,
        )
    if not pub_src.is_file():
        raise PolicyDenied(
            f"governance pack {package_id} missing trust/ed25519.pub",
            package_id=package_id,
        )

    doc_bytes = policy_src.read_bytes()
    sig_text = sig_src.read_text(encoding="utf-8")
    if not _nacl_available():
        raise PolicyDenied(
            "PyNaCl required to activate policy (pip install 'pantry[governance]')",
            package_id=package_id,
        )
    if not verify_policy(doc_bytes, sig_text, pub_src):
        raise PolicyDenied(
            f"governance pack {package_id} signature verification failed",
            package_id=package_id,
        )
    doc = PolicyDocument.from_bytes(doc_bytes)
    if doc.is_expired():
        raise PolicyDenied(
            f"governance pack {package_id} policy expired ({doc.expires_at})",
            package_id=package_id,
        )

    pdir = policy_dir(root)
    tdir = trust_dir(root)
    pdir.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)

    tmp_policy = pdir / f".{ACTIVE_POLICY_NAME}.tmp"
    tmp_sig = pdir / f".{ACTIVE_SIG_NAME}.tmp"
    tmp_pub = tdir / ".ed25519.pub.tmp"
    try:
        tmp_policy.write_bytes(doc_bytes)
        tmp_sig.write_text(sig_text if sig_text.endswith("\n") else sig_text + "\n", encoding="utf-8")
        shutil.copyfile(pub_src, tmp_pub)
        os.replace(tmp_policy, active_policy_path(root))
        os.replace(tmp_sig, active_sig_path(root))
        os.replace(tmp_pub, tdir / "ed25519.pub")
    finally:
        for p in (tmp_policy, tmp_sig, tmp_pub):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

    return policy_status(root)


def sign_policy_bytes(doc_bytes: bytes, seed_or_private: bytes) -> str:
    """Sign policy bytes; returns base64url signature (no padding). Test/tooling helper."""
    if not _nacl_available():
        raise RuntimeError("PyNaCl required to sign policies")
    from nacl.signing import SigningKey

    if len(seed_or_private) == 32:
        sk = SigningKey(seed_or_private)
    elif len(seed_or_private) == 64:
        sk = SigningKey(seed_or_private[:32])
    else:
        raise ValueError("private key must be 32-byte seed")
    sig = sk.sign(doc_bytes).signature
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")

