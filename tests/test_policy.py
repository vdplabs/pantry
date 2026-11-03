"""Table-driven tests for signed governance policy (fail-open by default)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from pantry.policy import (
    PolicyDenied,
    activate_from_governance_pack,
    assert_package_allowed,
    deactivate_policy,
    load_active_policy,
    policy_status,
    reset_deny_count,
    sign_policy_bytes,
    verify_policy,
)
from pantry.recipe import PackageRecipe
from pantry.resolve import ResolveError, resolve
from pantry.schemas import CapabilityRequest, PackageManifest, QualityTier
from pantry.store import PackageStore

nacl = pytest.importorskip("nacl")
from nacl.signing import SigningKey  # noqa: E402


def _pkg(**kwargs) -> PackageManifest:
    base = {
        "id": "pkg.allowed",
        "family": "demo",
        "quality_tier": QualityTier.standard,
        "ram_gb_min": 1,
        "ram_gb_comfortable": 2,
        "modalities": ["text"],
        "template_family": "chatml",
        "runtime": {"primary": "echo"},
        "listable": True,
    }
    base.update(kwargs)
    return PackageManifest.model_validate(base)


def _empty_recipe(package_id: str) -> PackageRecipe:
    return PackageRecipe(
        version=1,
        package_id=package_id,
        total_uncompressed_bytes=0,
        unique_cas_bytes=0,
        shared_cas_bytes=0,
        dedup_ratio=1.0,
        files=[],
    )


def _write_signed_policy(
    home: Path,
    *,
    packages: list[dict],
    issuer: str = "acme-corp",
    seed: bytes | None = None,
    tamper_json: bool = False,
    bad_sig: bool = False,
) -> SigningKey:
    seed = seed or bytes.fromhex("aa" * 32)
    sk = SigningKey(seed)
    doc = {
        "version": 1,
        "issuer": issuer,
        "issued_at": "2026-10-16T00:00:00Z",
        "expires_at": None,
        "mode": "allowlist",
        "packages": packages,
    }
    raw = json.dumps(doc, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    sig = sign_policy_bytes(raw, bytes(sk))
    if bad_sig:
        sig = sign_policy_bytes(raw + b"x", bytes(sk))
    if tamper_json:
        # Keep signature over original bytes; rewrite JSON so verify fails.
        pass
    pdir = home / "policy"
    tdir = pdir / "trust"
    pdir.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    policy_path = pdir / "active.policy.json"
    if tamper_json:
        tampered = json.loads(raw)
        tampered["issuer"] = "evil"
        policy_path.write_bytes(
            json.dumps(tampered, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        )
    else:
        policy_path.write_bytes(raw)
    (pdir / "active.policy.json.sig").write_text(sig + "\n", encoding="utf-8")
    pub = base64.urlsafe_b64encode(bytes(sk.verify_key)).decode("ascii").rstrip("=")
    (tdir / "ed25519.pub").write_text(pub + "\n", encoding="utf-8")
    return sk


def _install_gov_pack(
    store: PackageStore,
    *,
    packages: list[dict],
    package_id: str = "vdplabs.test-governance.standard.v1",
    seed: bytes | None = None,
) -> str:
    seed = seed or bytes.fromhex("bb" * 32)
    sk = SigningKey(seed)
    pack = store.package_dir(package_id)
    (pack / "policy").mkdir(parents=True, exist_ok=True)
    (pack / "trust").mkdir(parents=True, exist_ok=True)
    man = _pkg(
        id=package_id,
        family="test-governance",
        role="governance",
        modalities=["governance"],
        listable=False,
        runtime={"primary": "none"},
    )
    store.write_manifest(man)
    doc = {
        "version": 1,
        "issuer": "test-issuer",
        "issued_at": "2026-10-16T00:00:00Z",
        "expires_at": None,
        "mode": "allowlist",
        "packages": packages,
    }
    raw = json.dumps(doc, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    sig = sign_policy_bytes(raw, bytes(sk))
    (pack / "policy" / "policy.json").write_bytes(raw)
    (pack / "policy" / "policy.json.sig").write_text(sig + "\n", encoding="utf-8")
    pub = base64.urlsafe_b64encode(bytes(sk.verify_key)).decode("ascii").rstrip("=")
    (pack / "trust" / "ed25519.pub").write_text(pub + "\n", encoding="utf-8")
    return package_id


@pytest.fixture(autouse=True)
def _clean_deny_and_env(monkeypatch):
    reset_deny_count()
    monkeypatch.delenv("PANTRY_POLICY_STRICT", raising=False)
    yield
    reset_deny_count()


@pytest.mark.parametrize(
    "case,expect_active",
    [
        ("none", False),
        ("valid", True),
        ("tampered", False),
        ("bad_sig", False),
    ],
)
def test_load_active_policy_table(tmp_path, case, expect_active):
    home = tmp_path / "home"
    home.mkdir()
    allowed = _pkg(id="vdplabs.demo-chat.compact.v1")
    digest = _empty_recipe(allowed.id).content_digest()
    pkgs = [
        {
            "package_id": allowed.id,
            "family": "demo",
            "version": "compact.v1",
            "recipe_sha256": digest,
            "blob_sha256": [],
        }
    ]
    if case != "none":
        _write_signed_policy(
            home,
            packages=pkgs,
            tamper_json=(case == "tampered"),
            bad_sig=(case == "bad_sig"),
        )
    doc = load_active_policy(home)
    assert (doc is not None) is expect_active
    st = policy_status(home)
    assert st.active is expect_active


def test_fail_open_without_policy(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    man = _pkg(id="anything")
    assert_package_allowed(man, home=home)  # must not raise
    pkgs = [
        _pkg(id="vdplabs.demo-chat.compact.v1", quality_tier=QualityTier.compact, listable=True),
        _pkg(id="vdplabs.demo-chat.standard.v1", quality_tier=QualityTier.standard, listable=True),
    ]
    result = resolve(CapabilityRequest(modality="chat", ram_gb_max=8), pkgs, store=None)
    assert result.package_id


def test_allowlist_enforces_recipe_hash(tmp_path):
    home = tmp_path / "home"
    store = PackageStore(home)
    store.ensure()
    allowed = _pkg(id="pkg.allowed")
    denied = _pkg(id="pkg.denied")
    store.write_manifest(allowed)
    store.write_manifest(denied)
    good = _empty_recipe(allowed.id)
    good.save(store.recipe_path(allowed.id))
    bad = _empty_recipe(denied.id)
    bad.save(store.recipe_path(denied.id))

    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": allowed.id,
                "family": "demo",
                "version": "v1",
                "recipe_sha256": good.content_digest(),
                "blob_sha256": [],
            }
        ],
    )

    assert_package_allowed(allowed, home=home, store=store)
    with pytest.raises(PolicyDenied, match="not on the active"):
        assert_package_allowed(denied, home=home, store=store)

    # Wrong recipe hash for allowlisted name → deny
    wrong = _empty_recipe(allowed.id)
    # Force different digest by adding a fake file entry via to_dict mutation isn't possible;
    # use a different package_id in digest computation then overwrite policy entry.
    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": allowed.id,
                "family": "demo",
                "version": "v1",
                "recipe_sha256": "0" * 64,
                "blob_sha256": [],
            }
        ],
    )
    with pytest.raises(PolicyDenied, match="recipe digest mismatch"):
        assert_package_allowed(allowed, home=home, store=store, recipe_sha256=good.content_digest())


def test_resolve_denies_when_policy_filters_all(tmp_path):
    home = tmp_path / "home"
    store = PackageStore(home)
    store.ensure()
    a = _pkg(id="pkg.a", quality_tier=QualityTier.compact, listable=True)
    b = _pkg(id="pkg.b", quality_tier=QualityTier.standard, listable=True)
    store.write_manifest(a)
    store.write_manifest(b)
    # Policy allows neither (empty allowlist with a dummy entry for unrelated id)
    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": "pkg.other",
                "family": "x",
                "version": "v1",
                "recipe_sha256": "a" * 64,
                "blob_sha256": [],
            }
        ],
    )
    with pytest.raises(ResolveError, match="policy denied"):
        resolve(CapabilityRequest(modality="chat", ram_gb_max=8), [a, b], store=store)


def test_resolve_only_allowlisted(tmp_path):
    home = tmp_path / "home"
    store = PackageStore(home)
    store.ensure()
    a = _pkg(id="pkg.a", quality_tier=QualityTier.compact, listable=True, ram_gb_comfortable=1)
    b = _pkg(id="pkg.b", quality_tier=QualityTier.standard, listable=True, ram_gb_comfortable=2)
    store.write_manifest(a)
    store.write_manifest(b)
    ra = _empty_recipe(a.id)
    ra.save(store.recipe_path(a.id))
    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": a.id,
                "family": "demo",
                "version": "v1",
                "recipe_sha256": ra.content_digest(),
                "blob_sha256": [],
            }
        ],
    )
    result = resolve(CapabilityRequest(modality="chat", ram_gb_max=8), [a, b], store=store)
    assert result.package_id == a.id


def test_strict_mode_raises_on_bad_sig(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": "pkg.a",
                "family": "demo",
                "version": "v1",
                "recipe_sha256": "a" * 64,
                "blob_sha256": [],
            }
        ],
        bad_sig=True,
    )
    monkeypatch.setenv("PANTRY_POLICY_STRICT", "1")
    with pytest.raises(PolicyDenied, match="signature"):
        load_active_policy(home)


def test_activate_deactivate_governance_pack(tmp_path):
    home = tmp_path / "home"
    store = PackageStore(home)
    store.ensure()
    allowed = _pkg(id="pkg.allowed")
    store.write_manifest(allowed)
    digest = _empty_recipe(allowed.id).content_digest()
    gov_id = _install_gov_pack(
        store,
        packages=[
            {
                "package_id": allowed.id,
                "family": "demo",
                "version": "v1",
                "recipe_sha256": digest,
                "blob_sha256": [],
            }
        ],
    )
    st = activate_from_governance_pack(store, gov_id, home=home)
    assert st.active is True
    assert st.issuer == "test-issuer"
    assert st.package_count == 1
    doc = load_active_policy(home)
    assert doc is not None
    assert doc.entry_for(allowed.id) is not None

    deactivate_policy(home)
    assert load_active_policy(home) is None
    assert policy_status(home).active is False


def test_verify_policy_helper():
    sk = SigningKey(bytes.fromhex("cc" * 32))
    raw = b'{"version":1,"mode":"allowlist","packages":[]}\n'
    sig = sign_policy_bytes(raw, bytes(sk))
    assert verify_policy(raw, sig, bytes(sk.verify_key)) is True
    assert verify_policy(raw + b"x", sig, bytes(sk.verify_key)) is False


def test_name_alone_insufficient(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    man = _pkg(id="pkg.a")
    _write_signed_policy(
        home,
        packages=[
            {
                "package_id": "pkg.a",
                "family": "demo",
                "version": "v1",
                "recipe_sha256": "",
                "blob_sha256": [],
            }
        ],
    )
    with pytest.raises(PolicyDenied, match="no recipe_sha256 or blob_sha256"):
        assert_package_allowed(man, home=home)


def test_policy_require_denies_without_active_policy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PANTRY_POLICY_REQUIRE", "1")
    man = _pkg(id="pkg.a")
    with pytest.raises(PolicyDenied, match="PANTRY_POLICY_REQUIRE"):
        assert_package_allowed(man, home=home)
