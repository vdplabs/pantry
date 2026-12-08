"""Opt-in LAN fleet/pool: discover peers, route whole requests (no model sharding).

Disabled by default. Enable with ``PANTRY_FLEET=1`` and a shared
``PANTRY_FLEET_KEY`` (falls back to ``PANTRY_API_KEY`` when set).

Discovery uses UDP multicast beacons (stdlib only). Capability routing is
transparent proxy through the local daemon so OpenAI clients keep one base URL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("pantry.fleet")

MULTICAST_GROUP = "239.255.77.87"
MULTICAST_PORT = 18788
BEACON_INTERVAL_S = 2.0
PEER_TTL_S = 8.0
PROTOCOL_VERSION = 1


def fleet_enabled() -> bool:
    return os.environ.get("PANTRY_FLEET", "").strip().lower() in {"1", "true", "yes", "on"}


def fleet_key() -> str | None:
    key = os.environ.get("PANTRY_FLEET_KEY", "").strip()
    if key:
        return key
    api = os.environ.get("PANTRY_API_KEY", "").strip()
    return api or None


def get_catalog_url_safe() -> str | None:
    try:
        from pantry.catalog_sync import get_catalog_url

        return get_catalog_url()
    except Exception:  # noqa: BLE001
        return os.environ.get("PANTRY_CATALOG_URL") or None


def _node_id_path(home: Path) -> Path:
    return home / "fleet" / "node_id"


def stable_node_id(home: Path) -> str:
    path = _node_id_path(home)
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        nid = f"node-{uuid.uuid4().hex[:12]}"
        path.write_text(nid + "\n", encoding="utf-8")
        return nid
    except OSError:
        return f"node-{uuid.uuid4().hex[:12]}"


def pick_advertise_host(bind_host: str) -> str:
    """Pick a reachable LAN address when bound to 0.0.0.0 / ::."""
    h = (bind_host or "").strip() or "127.0.0.1"
    if h not in {"0.0.0.0", "::", "[::]"}:
        return h
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _sign(payload: dict[str, Any], key: str) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _verify(payload: dict[str, Any], key: str, sig: str) -> bool:
    expect = _sign(payload, key)
    return hmac.compare_digest(expect, (sig or "").strip().lower())


@dataclass
class PeerInfo:
    node_id: str
    name: str
    host: str
    port: int
    version: str
    ram_free_gb: float = 0.0
    ram_total_gb: float = 0.0
    packages: int = 0
    loaded: list[str] = field(default_factory=list)
    modalities: list[str] = field(default_factory=list)
    catalog_url: str | None = None
    last_seen: float = field(default_factory=time.time)
    rtt_ms: float | None = None
    self: bool = False

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "base_url": self.base_url,
            "version": self.version,
            "ram_free_gb": round(self.ram_free_gb, 2),
            "ram_total_gb": round(self.ram_total_gb, 2),
            "packages": self.packages,
            "loaded": list(self.loaded),
            "modalities": list(self.modalities),
            "catalog_url": self.catalog_url,
            "last_seen": self.last_seen,
            "age_seconds": round(max(0.0, time.time() - self.last_seen), 1),
            "rtt_ms": self.rtt_ms,
            "self": self.self,
        }


class FleetManager:
    """UDP multicast discovery + peer registry for whole-request routing."""

    def __init__(
        self,
        *,
        home: Path,
        bind_host: str,
        bind_port: int,
        key: str,
        local_snapshot: Any | None = None,
    ) -> None:
        self.home = home
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.key = key
        self.node_id = stable_node_id(home)
        self.advertise_host = pick_advertise_host(bind_host)
        self.name = socket.gethostname()
        self._local_snapshot = local_snapshot  # callable -> dict
        self._peers: dict[str, PeerInfo] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tx: threading.Thread | None = None
        self._rx: threading.Thread | None = None
        self._sock: socket.socket | None = None

    def start(self) -> None:
        if self._tx or self._rx:
            return
        self._stop.clear()
        try:
            self._sock = self._open_socket()
        except OSError as e:
            logger.warning("fleet multicast bind failed: %s", e)
            return
        self._tx = threading.Thread(target=self._beacon_loop, name="pantry-fleet-tx", daemon=True)
        self._rx = threading.Thread(target=self._recv_loop, name="pantry-fleet-rx", daemon=True)
        self._tx.start()
        self._rx.start()
        logger.info(
            "fleet discovery on %s:%s advertising %s:%s id=%s",
            MULTICAST_GROUP,
            MULTICAST_PORT,
            self.advertise_host,
            self.bind_port,
            self.node_id,
        )

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for t in (self._tx, self._rx):
            if t and t.is_alive():
                t.join(timeout=1.5)
        self._tx = None
        self._rx = None

    def _open_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        sock.bind(("", MULTICAST_PORT))
        mreq = struct.pack("=4sl", socket.inet_aton(MULTICAST_GROUP), socket.INADDR_ANY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.settimeout(1.0)
        return sock

    def _snapshot_fields(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        if callable(self._local_snapshot):
            try:
                snap = dict(self._local_snapshot() or {})
            except Exception as e:  # noqa: BLE001
                logger.debug("fleet local snapshot failed: %s", e)
        return {
            "v": PROTOCOL_VERSION,
            "id": self.node_id,
            "name": self.name,
            "host": self.advertise_host,
            "port": int(self.bind_port),
            "version": str(snap.get("version") or ""),
            "ts": time.time(),
            "ram_free_gb": float(snap.get("ram_free_gb") or 0.0),
            "ram_total_gb": float(snap.get("ram_total_gb") or 0.0),
            "packages": int(snap.get("packages") or 0),
            "loaded": list(snap.get("loaded") or [])[:32],
            "modalities": list(snap.get("modalities") or [])[:16],
            "catalog_url": snap.get("catalog_url"),
        }

    def _beacon_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                fields = self._snapshot_fields()
                sig = _sign(fields, self.key)
                packet = {**fields, "sig": sig}
                data = json.dumps(packet, separators=(",", ":")).encode("utf-8")
                self._sock.sendto(data, (MULTICAST_GROUP, MULTICAST_PORT))
                # Refresh self entry for dashboard.
                self._upsert_peer(fields, self_node=True)
            except Exception as e:  # noqa: BLE001
                logger.debug("fleet beacon send failed: %s", e)
            self._stop.wait(BEACON_INTERVAL_S)

    def _recv_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(65535)
            except socket.timeout:
                self._expire_peers()
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            try:
                packet = json.loads(data.decode("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(packet, dict):
                continue
            sig = str(packet.pop("sig", "") or "")
            if not _verify(packet, self.key, sig):
                continue
            if int(packet.get("v") or 0) != PROTOCOL_VERSION:
                continue
            nid = str(packet.get("id") or "")
            if not nid or nid == self.node_id:
                # Still refresh self if we hear our echo from another iface.
                if nid == self.node_id:
                    self._upsert_peer(packet, self_node=True)
                continue
            # Prefer advertised host; fall back to UDP source.
            if not packet.get("host"):
                packet["host"] = addr[0]
            self._upsert_peer(packet, self_node=False)
            self._expire_peers()

    def _upsert_peer(self, packet: dict[str, Any], *, self_node: bool) -> None:
        nid = str(packet.get("id") or "")
        if not nid:
            return
        peer = PeerInfo(
            node_id=nid,
            name=str(packet.get("name") or nid),
            host=str(packet.get("host") or "127.0.0.1"),
            port=int(packet.get("port") or 18787),
            version=str(packet.get("version") or ""),
            ram_free_gb=float(packet.get("ram_free_gb") or 0.0),
            ram_total_gb=float(packet.get("ram_total_gb") or 0.0),
            packages=int(packet.get("packages") or 0),
            loaded=[str(x) for x in (packet.get("loaded") or [])],
            modalities=[str(x) for x in (packet.get("modalities") or [])],
            catalog_url=(str(packet["catalog_url"]) if packet.get("catalog_url") else None),
            last_seen=time.time(),
            self=self_node,
        )
        with self._lock:
            prev = self._peers.get(nid)
            if prev and prev.rtt_ms is not None:
                peer.rtt_ms = prev.rtt_ms
            self._peers[nid] = peer

    def _expire_peers(self) -> None:
        now = time.time()
        with self._lock:
            dead = [k for k, p in self._peers.items() if (now - p.last_seen) > PEER_TTL_S and not p.self]
            for k in dead:
                self._peers.pop(k, None)

    def status(self) -> dict[str, Any]:
        peers = self.list_peers(include_self=True)
        others = [p for p in peers if not p.get("self")]
        return {
            "enabled": True,
            "node_id": self.node_id,
            "advertise": f"{self.advertise_host}:{self.bind_port}",
            "multicast": f"{MULTICAST_GROUP}:{MULTICAST_PORT}",
            "peer_count": len(others),
            "peers": peers,
            "routing": "proxy",
            "trust": "shared_fleet_key",
        }

    def list_peers(self, *, include_self: bool = True) -> list[dict[str, Any]]:
        self._expire_peers()
        with self._lock:
            items = list(self._peers.values())
        if not include_self:
            items = [p for p in items if not p.self]
        items.sort(key=lambda p: (not p.self, -p.ram_free_gb, p.name))
        return [p.to_dict() for p in items]

    def best_peer_for(
        self,
        *,
        package_id: str | None = None,
        modality: str | None = None,
        min_ram_gb: float = 0.0,
    ) -> PeerInfo | None:
        """Pick a remote peer that looks able to serve the request."""
        self._expire_peers()
        with self._lock:
            candidates = [p for p in self._peers.values() if not p.self]
        scored: list[tuple[float, PeerInfo]] = []
        mod = (modality or "").lower().strip()
        for p in candidates:
            if min_ram_gb and p.ram_free_gb < min_ram_gb:
                continue
            if mod and p.modalities and mod not in {m.lower() for m in p.modalities}:
                # Soft preference — still allow if modalities unknown/empty.
                if p.modalities:
                    continue
            score = p.ram_free_gb
            if package_id and package_id in p.loaded:
                score += 100.0
            if p.rtt_ms is not None:
                score -= min(p.rtt_ms, 50.0) / 10.0
            scored.append((score, p))
        if not scored:
            return None
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1]


_fleet: FleetManager | None = None
_fleet_lock = threading.Lock()


def get_fleet() -> FleetManager | None:
    return _fleet


def set_fleet(manager: FleetManager | None) -> None:
    global _fleet
    with _fleet_lock:
        if _fleet is not None and _fleet is not manager:
            try:
                _fleet.stop()
            except Exception:  # noqa: BLE001
                pass
        _fleet = manager


def _peer_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = dict(extra or {})
    key = fleet_key()
    if key and "authorization" not in {k.lower() for k in hdrs}:
        hdrs["Authorization"] = f"Bearer {key}"
    hdrs["X-Pantry-Fleet-Hop"] = "1"
    return hdrs


async def proxy_request(
    peer: PeerInfo,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    timeout: float = 120.0,
) -> tuple[int, dict[str, str], bytes]:
    """Forward one HTTP request to a peer (buffered; for non-stream JSON)."""
    import httpx

    url = f"{peer.base_url.rstrip('/')}{path}"
    hdrs = _peer_headers(headers)
    async with httpx.AsyncClient(timeout=timeout) as client:
        t0 = time.time()
        resp = await client.request(method, url, headers=hdrs, json=json_body)
        rtt = (time.time() - t0) * 1000.0
        peer.rtt_ms = round(rtt, 1)
        return resp.status_code, dict(resp.headers), resp.content


async def proxy_stream(
    peer: PeerInfo,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    timeout: float = 600.0,
):
    """Async iterator of bytes from a peer streaming response."""
    import httpx

    url = f"{peer.base_url.rstrip('/')}{path}"
    hdrs = _peer_headers(headers)
    client = httpx.AsyncClient(timeout=timeout)
    t0 = time.time()
    req = client.build_request(method, url, headers=hdrs, json=json_body)
    resp = await client.send(req, stream=True)
    peer.rtt_ms = round((time.time() - t0) * 1000.0, 1)
    if resp.status_code >= 400:
        body = await resp.aread()
        await resp.aclose()
        await client.aclose()
        raise RuntimeError(
            f"fleet peer {peer.base_url} returned {resp.status_code}: "
            f"{body.decode('utf-8', errors='replace')[:400]}"
        )

    async def _iter():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return resp.status_code, dict(resp.headers), _iter()
