from __future__ import annotations

from pantry.fleet import (
    FleetManager,
    PeerInfo,
    _sign,
    _verify,
    fleet_enabled,
    fleet_key,
)


def test_fleet_sign_verify_roundtrip():
    payload = {"v": 1, "id": "node-abc", "host": "10.0.0.2", "port": 18787, "ts": 1.0}
    key = "cluster-secret"
    sig = _sign(payload, key)
    assert _verify(payload, key, sig)
    assert not _verify(payload, key, "0" * 64)
    assert not _verify(payload, "other", sig)


def test_best_peer_prefers_loaded_and_ram(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTRY_FLEET_KEY", "k")
    mgr = FleetManager(
        home=tmp_path,
        bind_host="127.0.0.1",
        bind_port=18787,
        key="k",
        local_snapshot=lambda: {},
    )
    with mgr._lock:
        mgr._peers["a"] = PeerInfo(
            node_id="a",
            name="a",
            host="10.0.0.1",
            port=18787,
            version="0.5.4",
            ram_free_gb=8.0,
            loaded=["pkg.small"],
            modalities=["text"],
        )
        mgr._peers["b"] = PeerInfo(
            node_id="b",
            name="b",
            host="10.0.0.2",
            port=18787,
            version="0.5.4",
            ram_free_gb=40.0,
            loaded=["pkg.big"],
            modalities=["text"],
        )
        mgr._peers["self"] = PeerInfo(
            node_id="self",
            name="self",
            host="127.0.0.1",
            port=18787,
            version="0.5.4",
            self=True,
            ram_free_gb=99.0,
            loaded=["pkg.big"],
        )
    peer = mgr.best_peer_for(package_id="pkg.big", modality="text", min_ram_gb=16.0)
    assert peer is not None
    assert peer.node_id == "b"


def test_fleet_env_helpers(monkeypatch):
    monkeypatch.delenv("PANTRY_FLEET", raising=False)
    monkeypatch.delenv("PANTRY_FLEET_KEY", raising=False)
    monkeypatch.delenv("PANTRY_API_KEY", raising=False)
    assert not fleet_enabled()
    assert fleet_key() is None
    monkeypatch.setenv("PANTRY_FLEET", "1")
    monkeypatch.setenv("PANTRY_API_KEY", "api")
    assert fleet_enabled()
    assert fleet_key() == "api"
    monkeypatch.setenv("PANTRY_FLEET_KEY", "fleet")
    assert fleet_key() == "fleet"
