from __future__ import annotations

from pantry.menubar import connect_host


def test_connect_host_maps_wildcard_binds_to_loopback():
    assert connect_host("0.0.0.0") == "127.0.0.1"
    assert connect_host("::") == "127.0.0.1"
    assert connect_host("[::]") == "127.0.0.1"


def test_connect_host_preserves_explicit_targets():
    assert connect_host("127.0.0.1") == "127.0.0.1"
    assert connect_host("192.168.1.10") == "192.168.1.10"
    assert connect_host("") == "127.0.0.1"
