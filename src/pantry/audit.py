"""Append-only, metadata-only audit trail (Patent Claim 3: zero-retention).

Records who / what model / when / resolve outcome / policy decision for pull,
load, unload, resolve, and inference. Never records prompts, completions,
images, audio, or other user content.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import socket
import threading
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pantry.config import default_home

logger = logging.getLogger("pantry.audit")

# Keys that must never appear in an audit record (zero-retention / Claim 3).
FORBIDDEN_CONTENT_KEYS = frozenset(
    {
        "prompt",
        "prompts",
        "completion",
        "completions",
        "messages",
        "content",
        "input",
        "inputs",
        "output",
        "outputs",
        "text",
        "delta",
        "image",
        "images",
        "audio",
        "transcription",
        "embedding",
        "embeddings",
        "b64_json",
        "data_url",
        "file",
        "files",
        "body",
        "request_body",
        "response_body",
        "kv_cache",
        "logits",
    }
)

_actor_ctx: ContextVar[str | None] = ContextVar("pantry_audit_actor", default=None)
_client_ctx: ContextVar[str | None] = ContextVar("pantry_audit_client", default=None)
_policy_ctx: ContextVar[str] = ContextVar("pantry_audit_policy", default="inactive")
_request_id_ctx: ContextVar[str | None] = ContextVar("pantry_audit_request_id", default=None)

_lock = threading.Lock()
_syslog_logger: logging.Logger | None = None


@dataclass
class AuditEvent:
    """Structured audit record — metadata only."""

    ts: str
    action: str
    outcome: str  # success | denied | error | not_found
    actor: str
    package_id: str | None = None
    model: str | None = None
    modality: str | None = None
    policy: str = "inactive"  # inactive | allow | deny
    resolve: dict[str, Any] | None = None
    status: int | None = None
    duration_ms: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    client: str | None = None
    request_id: str | None = None
    detail: str | None = None
    recipe_sha256: str | None = None
    policy_issuer: str | None = None
    policy_version: int | None = None
    host: str = field(default_factory=lambda: socket.gethostname())

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        return sanitize_audit_payload(raw)


def set_request_context(
    *,
    actor: str | None = None,
    client: str | None = None,
    request_id: str | None = None,
) -> None:
    if actor is not None:
        _actor_ctx.set(actor)
    if client is not None:
        _client_ctx.set(client)
    if request_id is not None:
        _request_id_ctx.set(request_id)


def set_policy_decision(decision: str) -> None:
    _policy_ctx.set(decision)


def get_policy_decision() -> str:
    return _policy_ctx.get()


def clear_request_context() -> None:
    _actor_ctx.set(None)
    _client_ctx.set(None)
    _request_id_ctx.set(None)
    _policy_ctx.set("inactive")


def default_actor() -> str:
    override = _actor_ctx.get()
    if override:
        return override
    env = os.environ.get("PANTRY_AUDIT_ACTOR", "").strip()
    if env:
        return env
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return f"uid:{os.getuid()}" if hasattr(os, "getuid") else "unknown"


def audit_enabled() -> bool:
    return os.environ.get("PANTRY_AUDIT", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def audit_dir(home: Path | None = None) -> Path:
    return (home or default_home()) / "audit"


def audit_log_path(home: Path | None = None) -> Path:
    return audit_dir(home) / "events.jsonl"


def siem_mode() -> str:
    """off | syslog | json — how to ship beyond the local append-only file."""
    return os.environ.get("PANTRY_AUDIT_SIEM", "off").strip().lower() or "off"


def sanitize_audit_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop any content-bearing keys (defense in depth for Claim 3)."""
    out: dict[str, Any] = {}
    for k, v in payload.items():
        key = str(k).lower()
        if key in FORBIDDEN_CONTENT_KEYS:
            continue
        if any(f in key for f in ("prompt", "completion", "message", "embedding", "transcript")):
            continue
        if isinstance(v, dict):
            out[k] = sanitize_audit_payload(v)
        elif isinstance(v, list):
            # Never keep list-of-messages style payloads.
            if v and isinstance(v[0], dict):
                continue
            out[k] = v
        else:
            out[k] = v
    return out


def _ensure_syslog() -> logging.Logger | None:
    global _syslog_logger
    if _syslog_logger is not None:
        return _syslog_logger
    try:
        from logging.handlers import SysLogHandler

        lg = logging.getLogger("pantry.audit.siem")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        if not lg.handlers:
            address: str | tuple[str, int]
            env_addr = os.environ.get("PANTRY_AUDIT_SYSLOG", "").strip()
            if env_addr:
                if ":" in env_addr and not env_addr.startswith("/"):
                    host, _, port_s = env_addr.rpartition(":")
                    address = (host, int(port_s))
                else:
                    address = env_addr
            elif Path("/var/run/syslog").exists():
                address = "/var/run/syslog"
            elif Path("/dev/log").exists():
                address = "/dev/log"
            else:
                address = ("127.0.0.1", 514)
            handler = SysLogHandler(address=address)
            handler.setFormatter(logging.Formatter("pantry-audit: %(message)s"))
            lg.addHandler(handler)
        _syslog_logger = lg
        return lg
    except Exception as e:  # noqa: BLE001
        logger.warning("audit syslog sink unavailable: %s", e)
        return None


def _ship_siem(line: str) -> None:
    mode = siem_mode()
    if mode in {"", "off", "none", "0"}:
        return
    if mode == "syslog":
        lg = _ensure_syslog()
        if lg is not None:
            lg.info(line)
        return
    if mode == "json":
        # Second append-only stream for SIEM agents (filebeat, etc.), or stdout.
        path = os.environ.get("PANTRY_AUDIT_SIEM_PATH", "").strip()
        if path in {"-", "stdout"}:
            print(line, flush=True)
            return
        if not path:
            path = str(audit_dir() / "siem.jsonl")
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            logger.warning("audit SIEM json write failed: %s", e)
        return
    logger.warning("unknown PANTRY_AUDIT_SIEM=%s (use off|syslog|json)", mode)


def _enrich_provenance(
    *,
    package_id: str | None,
    home: Path | None,
    recipe_sha256: str | None,
    policy_issuer: str | None,
    policy_version: int | None,
) -> tuple[str | None, str | None, int | None]:
    """Best-effort recipe digest + active policy identity (never content)."""
    digest = (recipe_sha256 or "").strip().lower() or None
    issuer = policy_issuer
    version = policy_version
    root = home or default_home()
    try:
        from pantry.policy import load_active_policy

        doc = load_active_policy(root)
        if doc is not None:
            if issuer is None:
                issuer = doc.issuer or None
            if version is None:
                version = int(doc.version)
    except Exception:  # noqa: BLE001
        pass
    if not digest and package_id:
        try:
            from pantry.store import PackageStore

            store = PackageStore(root)
            recipe = store.load_recipe(package_id)
            if recipe is not None:
                digest = recipe.content_digest()
        except Exception:  # noqa: BLE001
            pass
    return digest, issuer, version


def emit(
    action: str,
    *,
    outcome: str = "success",
    package_id: str | None = None,
    model: str | None = None,
    modality: str | None = None,
    policy: str | None = None,
    resolve: dict[str, Any] | None = None,
    status: int | None = None,
    duration_ms: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    detail: str | None = None,
    home: Path | None = None,
    actor: str | None = None,
    recipe_sha256: str | None = None,
    policy_issuer: str | None = None,
    policy_version: int | None = None,
) -> dict[str, Any] | None:
    """Append one metadata-only audit event. Returns the written record or None if disabled."""
    if not audit_enabled():
        return None

    digest, issuer, version = _enrich_provenance(
        package_id=package_id,
        home=home,
        recipe_sha256=recipe_sha256,
        policy_issuer=policy_issuer,
        policy_version=policy_version,
    )

    event = AuditEvent(
        ts=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        action=action,
        outcome=outcome,
        actor=actor or default_actor(),
        package_id=package_id,
        model=model,
        modality=modality,
        policy=policy if policy is not None else get_policy_decision(),
        resolve=sanitize_audit_payload(resolve) if isinstance(resolve, dict) else None,
        status=status,
        duration_ms=duration_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        client=_client_ctx.get(),
        request_id=_request_id_ctx.get(),
        detail=(detail[:240] if detail else None),
        recipe_sha256=digest,
        policy_issuer=issuer,
        policy_version=version,
    )
    record = event.to_dict()
    # Hard guarantee: strip again after construction.
    record = sanitize_audit_payload(record)
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False)

    root = home or default_home()
    path = audit_log_path(root)
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        _ship_siem(line)
    except OSError as e:
        logger.warning("audit append failed: %s", e)
        return None
    return record


def read_recent(home: Path | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
    path = audit_log_path(home)
    if not path.is_file():
        return []
    limit = max(1, min(int(limit), 1000))
    try:
        # Efficient-ish tail for moderate files.
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = 8192
            data = b""
            while size > 0 and data.count(b"\n") <= limit:
                step = min(block, size)
                size -= step
                f.seek(size)
                data = f.read(step) + data
        lines = [ln for ln in data.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        out: list[dict[str, Any]] = []
        for ln in lines[-limit:]:
            try:
                out.append(sanitize_audit_payload(json.loads(ln)))
            except json.JSONDecodeError:
                continue
        return out
    except OSError:
        return []


def audit_status(home: Path | None = None) -> dict[str, Any]:
    path = audit_log_path(home)
    size = path.stat().st_size if path.is_file() else 0
    return {
        "enabled": audit_enabled(),
        "path": str(path),
        "bytes": size,
        "siem": siem_mode(),
        "content_policy": "metadata_only",
        "forbidden_keys": sorted(FORBIDDEN_CONTENT_KEYS),
        "claim": "zero-retention metadata audit (provisional patent claim 3)",
    }


def assert_no_content(record: dict[str, Any]) -> None:
    """Test helper: raise if a record appears to contain user content keys."""
    stack: list[Any] = [record]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                key = str(k).lower()
                if key in FORBIDDEN_CONTENT_KEYS:
                    raise AssertionError(f"forbidden audit key present: {k}")
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)


def iter_events(home: Path | None = None) -> Iterable[dict[str, Any]]:
    path = audit_log_path(home)
    if not path.is_file():
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield sanitize_audit_payload(json.loads(line))
            except json.JSONDecodeError:
                continue

