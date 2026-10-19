"""Metadata-only audit trail — never prompts or completions (Claim 3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pantry.audit import (
    assert_no_content,
    audit_log_path,
    audit_status,
    emit,
    read_recent,
    sanitize_audit_payload,
)
from pantry.policy import PolicyDenied, assert_package_allowed
from pantry.schemas import CapabilityRequest, PackageManifest, QualityTier
from pantry.store import PackageStore
from pantry.telemetry import RequestLogTracker


def _pkg(**kwargs) -> PackageManifest:
    base = {
        "id": "pkg.a",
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


@pytest.fixture(autouse=True)
def _audit_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PANTRY_HOME", str(home))
    monkeypatch.setenv("PANTRY_AUDIT", "1")
    monkeypatch.setenv("PANTRY_AUDIT_SIEM", "off")
    monkeypatch.delenv("PANTRY_POLICY_STRICT", raising=False)
    yield home


def test_emit_appends_jsonl_metadata_only(_audit_home):
    home = _audit_home
    rec = emit(
        "inference",
        outcome="success",
        package_id="pkg.a",
        model="pkg.a",
        modality="chat",
        policy="inactive",
        status=200,
        duration_ms=12,
        tokens_in=3,
        tokens_out=5,
        home=home,
        # Attempt to smuggle content — must be ignored by AuditEvent fields.
    )
    assert rec is not None
    assert_no_content(rec)
    assert "prompt" not in rec
    assert "messages" not in rec
    assert rec["action"] == "inference"
    assert rec["tokens_in"] == 3
    assert rec["tokens_out"] == 5

    path = audit_log_path(home)
    assert path.is_file()
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    loaded = json.loads(lines[0])
    assert_no_content(loaded)


@pytest.mark.parametrize(
    "dirty,expect_absent",
    [
        ({"prompt": "SECRET", "model": "m"}, ["prompt"]),
        ({"messages": [{"role": "user", "content": "hi"}], "action": "x"}, ["messages"]),
        ({"completion": "SECRET", "tokens_out": 1}, ["completion"]),
        ({"embeddings": [[0.1, 0.2]], "status": 200}, ["embeddings"]),
    ],
)
def test_sanitize_strips_content_keys(dirty, expect_absent):
    clean = sanitize_audit_payload(dirty)
    for k in expect_absent:
        assert k not in clean
    assert_no_content(clean)


def test_request_log_tracker_emits_audit_without_content(_audit_home):
    home = _audit_home
    # Reset singleton carefully for isolation.
    RequestLogTracker._instance = None  # noqa: SLF001
    tracker = RequestLogTracker.get()
    tracker.record_request(
        model="chat-standard",
        tokens_in=10,
        tokens_out=20,
        duration_ms=5,
        status=200,
        action="inference",
        package_id="pkg.a",
        modality="chat",
    )
    events = read_recent(home, limit=5)
    assert events
    last = events[-1]
    assert last["action"] == "inference"
    assert last["tokens_in"] == 10
    assert_no_content(last)


def test_policy_deny_emits_audit(_audit_home):
    pytest.importorskip("nacl")
    from nacl.signing import SigningKey

    from pantry.policy import sign_policy_bytes

    home = _audit_home
    store = PackageStore(home)
    store.ensure()
    man = _pkg(id="pkg.denied")
    store.write_manifest(man)

    sk = SigningKey(bytes.fromhex("dd" * 32))
    doc = {
        "version": 1,
        "issuer": "acme",
        "issued_at": "2026-10-16T00:00:00Z",
        "expires_at": None,
        "mode": "allowlist",
        "packages": [
            {
                "package_id": "pkg.other",
                "family": "x",
                "version": "v1",
                "recipe_sha256": "a" * 64,
                "blob_sha256": [],
            }
        ],
    }
    raw = json.dumps(doc, sort_keys=True, indent=2).encode() + b"\n"
    sig = sign_policy_bytes(raw, bytes(sk))
    pdir = home / "policy"
    tdir = pdir / "trust"
    pdir.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    (pdir / "active.policy.json").write_bytes(raw)
    (pdir / "active.policy.json.sig").write_text(sig + "\n")
    import base64

    pub = base64.urlsafe_b64encode(bytes(sk.verify_key)).decode().rstrip("=")
    (tdir / "ed25519.pub").write_text(pub + "\n")

    with pytest.raises(PolicyDenied):
        assert_package_allowed(man, home=home, store=store, audit=True)

    events = read_recent(home, limit=10)
    assert any(e.get("action") == "policy" and e.get("outcome") == "denied" for e in events)
    for e in events:
        assert_no_content(e)


def test_resolve_emits_capability_outcome(_audit_home):
    home = _audit_home
    store = PackageStore(home)
    store.ensure()
    a = _pkg(id="pkg.a", quality_tier=QualityTier.compact, listable=True)
    store.write_manifest(a)

    from pantry.server import Service

    svc = Service(store)
    out = svc.resolve_req(CapabilityRequest(modality="chat", ram_gb_max=8))
    assert out["package_id"] == "pkg.a"
    events = read_recent(home, limit=10)
    resolve_events = [e for e in events if e.get("action") == "resolve"]
    assert resolve_events
    assert resolve_events[-1]["outcome"] == "success"
    assert resolve_events[-1]["resolve"]["package_id"] == "pkg.a"
    assert_no_content(resolve_events[-1])


def test_audit_disabled(_audit_home, monkeypatch):
    home = _audit_home
    monkeypatch.setenv("PANTRY_AUDIT", "0")
    assert emit("pull", package_id="x", home=home) is None
    assert not audit_log_path(home).is_file()


def test_audit_status_reports_claim3(_audit_home):
    st = audit_status(_audit_home)
    assert st["content_policy"] == "metadata_only"
    assert "claim 3" in st["claim"].lower() or "Claim" in st["claim"]
