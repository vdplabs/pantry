from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

from pantry import __version__
from pantry.memory import apply_protection_limits, clear_metal_cache
from pantry.memory import snapshot as memory_snapshot
from pantry.models_api import list_model_entries
from pantry.pull import PullError, pull_package
from pantry.resolve import ResolveError, find_by_model_string, resolve
from pantry.runtime import RuntimeHub
from pantry.scheduler import Scheduler
from pantry.schemas import (
    AdapterApplyRequest,
    AdapterApplyResponse,
    AdapterInfo,
    AdapterListResponse,
    AdapterUnloadRequest,
    AdapterUnloadResponse,
    AudioGenerateRequest,
    CapabilityRequest,
    ChatMessage,
    CompleteRequest,
    CreatePackBody,
    EmbeddingRequest,
    GrammarValidateRequest,
    GrammarValidateResponse,
    ImageGenerateRequest,
    LoadBody,
    PackageManifest,
    PrefixCacheClearResponse,
    PrefixCacheStats,
    PullBody,
    QualityTier,
    RebindPackBody,
    RenameAliasBody,
    RerankMeta,
    RerankMetaBilledUnits,
    RerankMetaTokens,
    RerankRequest,
    RerankResponse,
    RerankResultItem,
    SetDraftBody,
    StoragePruneRequest,
    StoragePruneResponse,
    StorageStatsResponse,
    SpeculativeBenchmarkRequest,
    SpeculativeBenchmarkResponse,
    SpeculativePairInfo,
    TextCompleteRequest,
    UnloadBody,
    VideoGenerateRequest,
)
from pantry.store import PackageStore
from pantry.telemetry import (
    RequestLogTracker,
    TelemetryCollector,
    TelemetryPersistenceManager,
    TokenMetricsTracker,
)
from pantry.template import apply_chat_template


def _estimate_usage(pkg: PackageManifest, messages: list, completion: str) -> dict[str, Any]:
    """Rough token counts fallback when runtime cannot report exact counts."""
    prompt = apply_chat_template(pkg, messages)
    prompt_tokens = max(1, len(prompt) // 4)
    completion_tokens = max(0, len(completion) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": 0},
    }


def _is_text_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return bool(mods & {"text", "vision", "vlm", "multimodal"}) or (pkg.role or "").lower() in {"chat", "text", "vision", "vlm"}


def _is_vision_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return bool(mods & {"vision", "vlm", "multimodal"}) or (pkg.role or "").lower() in {"vision", "vlm"}


def _is_image_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return "image_gen" in mods or (pkg.role or "").lower() in {"image_gen", "image"}


def _is_music_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return "music" in mods or (pkg.role or "").lower() in {"music", "audio_gen"}


def _is_video_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return "video" in mods or (pkg.role or "").lower() in {"video", "video_gen"}


def _is_stt_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return bool(mods & {"stt", "transcribe", "transcription", "speech_to_text", "audio_transcription"}) or (pkg.role or "").lower() in {"transcribe", "stt"}


def _is_embed_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return "embed" in mods or (pkg.role or "").lower() in {"embed", "embedding"}


def _is_rerank_package(pkg: PackageManifest) -> bool:
    mods = {m.lower() for m in pkg.modalities}
    return bool(mods & {"rerank", "cross-encoder", "rank"}) or (pkg.role or "").lower() in {"rerank", "cross-encoder", "rank"}


def _parse_tool_calls(
    text: str,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> list[dict[str, Any]] | None:
    from pantry.grammar import StrictToolCallGuard

    return StrictToolCallGuard.parse_and_validate(text, tools=tools, tool_choice=tool_choice)


class Service:
    def __init__(self, store: PackageStore, worker_isolation: bool = False) -> None:
        self.store = store
        self.scheduler = Scheduler()
        self.runtimes = RuntimeHub(store, worker_isolation=worker_isolation)
        self.active_streams: int = 0
        self._model_last_used: dict[str, float] = {}
        self._idle_timeout_seconds: float = float(os.environ.get("PANTRY_IDLE_TIMEOUT", "300"))
        self._start_time: float = time.time()
        self._active_operations: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._idle_reaper_task: asyncio.Task[None] | None = None
        self._stop_reaper: asyncio.Event = asyncio.Event()

        # Telemetry & activity persistence across daemon restarts
        self._persistence = TelemetryPersistenceManager.get(self.store.root)
        persisted_events = self._persistence.load()
        if persisted_events:
            self._recent_events = list(persisted_events)[-25:]
            self._recent_events.append({
                "time": time.strftime("%H:%M:%S"),
                "timestamp": time.time(),
                "message": f"Daemon started (v{__version__}) on 127.0.0.1:18787",
            })
        else:
            self._recent_events = [
                {"time": time.strftime("%H:%M:%S"), "timestamp": time.time(), "message": f"Daemon started (v{__version__}) on 127.0.0.1:18787"}
            ]
        self._persistence.set_activity_provider(lambda: self._recent_events)
        self._persistence.ensure_atexit_hook()

    def touch_model(self, model_id: str) -> None:
        with self._lock:
            self._model_last_used[model_id] = time.time()
        try:
            state = self.store.read_state()
            if model_id not in state.get("loaded", []):
                self.store.mark_loaded(model_id)
        except Exception:
            pass

    def reap_idle_models(self) -> list[str]:
        """Evict loaded models whose idle time exceeds PANTRY_IDLE_TIMEOUT, unless pinned."""
        if self._idle_timeout_seconds <= 0:
            return []
        now = time.time()
        evicted: list[str] = []
        try:
            state = self.store.read_state()
            loaded = list(state.get("loaded", []))
            pinned = set(state.get("pinned", []))
        except Exception:
            return []

        with self._lock:
            active_models = {
                str(op.get("model")) for op in self._active_operations.values() if op.get("model")
            }

        # Pressure-aware threshold: if system memory is under critical pressure (>85%),
        # aggressively evict idle models that haven't been touched in 30 seconds to prevent OS lockup.
        effective_timeout = self._idle_timeout_seconds
        try:
            from pantry.memory import snapshot as mem_snap

            snap = mem_snap(max_age=5.0)
            if snap.get("pressure") == "critical":
                effective_timeout = min(30.0, self._idle_timeout_seconds)
        except Exception:
            pass

        for model_id in loaded:
            if model_id in pinned:
                continue
            if model_id in active_models:
                continue
            last_used = self._model_last_used.get(model_id, self._start_time)
            if (now - last_used) >= effective_timeout:
                try:
                    self.runtimes.unload(model_id)
                except Exception as exc:
                    import logging

                    logging.getLogger("pantry").warning("Error unloading idle model %s: %s", model_id, exc)
                self.store.mark_unloaded(model_id)
                with self._lock:
                    self._model_last_used.pop(model_id, None)
                reason = (
                    "Critical memory pressure"
                    if effective_timeout < self._idle_timeout_seconds
                    else "Idle TTL expired"
                )
                self.log_event(f"{reason}: evicted {model_id} after {int(now - last_used)}s idle")
                evicted.append(model_id)
        return evicted

    def start_idle_reaper(self) -> None:
        self._stop_reaper.clear()
        if self._idle_reaper_task is None or self._idle_reaper_task.done():
            try:
                loop = asyncio.get_running_loop()
                self._idle_reaper_task = loop.create_task(self._idle_reaper_loop())
            except RuntimeError:
                pass

    async def _idle_reaper_loop(self) -> None:
        while not self._stop_reaper.is_set():
            try:
                poll_interval = max(1.0, min(15.0, self._idle_timeout_seconds / 2 if self._idle_timeout_seconds > 0 else 15.0))
                await asyncio.sleep(poll_interval)
                if self._idle_timeout_seconds > 0:
                    self.reap_idle_models()
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def stop_idle_reaper(self) -> None:
        self._stop_reaper.set()
        if self._idle_reaper_task and not self._idle_reaper_task.done():
            self._idle_reaper_task.cancel()
            try:
                await self._idle_reaper_task
            except asyncio.CancelledError:
                pass

    def get_idle_countdown(self, model_id: str) -> float | None:
        with self._lock:
            if self._idle_timeout_seconds <= 0:
                return None
            last_used = self._model_last_used.get(model_id, self._start_time)
            elapsed = time.time() - last_used
            return max(0.0, round(self._idle_timeout_seconds - elapsed, 1))


    def log_event(self, message: str) -> None:
        with self._lock:
            self._recent_events.append({
                "time": time.strftime("%H:%M:%S"),
                "timestamp": time.time(),
                "message": message,
            })
            if len(self._recent_events) > 30:
                self._recent_events.pop(0)
        try:
            self._persistence.save(self._recent_events)
        except Exception:
            pass

    def start_operation(self, op_id: str, model_or_package_id: str, activity: str, modality: str = "text") -> None:
        with self._lock:
            self._active_operations[op_id] = {
                "op_id": op_id,
                "model": model_or_package_id,
                "activity": activity,
                "modality": modality,
                "start_time": time.time(),
            }
            self._recent_events.append({
                "time": time.strftime("%H:%M:%S"),
                "timestamp": time.time(),
                "message": f"Started: {activity} ({model_or_package_id})",
            })
            if len(self._recent_events) > 30:
                self._recent_events.pop(0)
        try:
            self._persistence.save(self._recent_events)
        except Exception:
            pass

    def finish_operation(self, op_id: str) -> None:
        with self._lock:
            op = self._active_operations.pop(op_id, None)
            if op:
                dur = round(time.time() - op["start_time"], 2)
                self._recent_events.append({
                    "time": time.strftime("%H:%M:%S"),
                    "timestamp": time.time(),
                    "message": f"Finished operation ({dur}s) for {op['model']}",
                })
            if len(self._recent_events) > 30:
                self._recent_events.pop(0)
        try:
            self._persistence.save(self._recent_events)
        except Exception:
            pass

    def set_loading(self, model_or_package_id: str | None, activity: str | None = None) -> None:
        with self._lock:
            if model_or_package_id is None:
                self.finish_operation("_legacy_op")
            else:
                self.start_operation("_legacy_op", model_or_package_id, activity or "Loading weights…", "text")

    def get_loading_info(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            ops = [
                {
                    "op_id": op["op_id"],
                    "model": op["model"],
                    "activity": op["activity"],
                    "modality": op.get("modality", "text"),
                    "elapsed_seconds": round(now - op["start_time"], 1),
                }
                for op in self._active_operations.values()
            ]
            primary = ops[-1] if ops else None
            return {
                "is_busy": len(ops) > 0,
                "active_count": len(ops),
                "operations": ops,
                "loading": primary["model"] if primary else None,
                "activity": primary["activity"] if primary else None,
                "elapsed_seconds": primary["elapsed_seconds"] if primary else 0.0,
                "events": list(self._recent_events),
            }

    @contextmanager
    def tracking_load(self, model_or_package_id: str, activity: str = "Loading model…", modality: str = "text"):
        op_id = f"op-{uuid.uuid4().hex[:8]}"
        self.start_operation(op_id, model_or_package_id, activity, modality)
        try:
            yield op_id
        finally:
            self.finish_operation(op_id)

    def packages(self) -> list[PackageManifest]:
        return self.store.list_manifests()

    def _ready(self, p: PackageManifest) -> bool:
        return self.store.weights_ready(p)

    def resolve_req(self, req: CapabilityRequest) -> dict[str, Any]:
        from pantry.audit import emit as audit_emit

        try:
            result = resolve(req, self.packages(), is_ready=self._ready, store=self.store)
        except ResolveError as e:
            audit_emit(
                "resolve",
                outcome="not_found" if "policy denied" not in e.message.lower() else "denied",
                modality=getattr(req, "modality", None),
                status=403 if "policy denied" in e.message.lower() else 404,
                detail=e.message,
                resolve={
                    "modality": getattr(req, "modality", None),
                    "quality": str(getattr(req, "quality_tier", None) or ""),
                    "ram_gb_max": getattr(req, "ram_gb_max", None),
                    "error": e.message[:200],
                },
                home=self.store.root,
            )
            raise HTTPException(status_code=404, detail=e.message) from e
        payload = result.model_dump()
        audit_emit(
            "resolve",
            outcome="success",
            package_id=result.package_id,
            model=result.package_id,
            modality=getattr(req, "modality", None),
            status=200,
            resolve={
                "modality": getattr(req, "modality", None),
                "quality": str(getattr(req, "quality_tier", None) or ""),
                "ram_gb_max": getattr(req, "ram_gb_max", None),
                "package_id": result.package_id,
                "draft_package_id": (result.plan or {}).get("draft_package_id")
                if isinstance(result.plan, dict)
                else None,
                "speculative": bool((result.plan or {}).get("speculative"))
                if isinstance(result.plan, dict)
                else False,
            },
            home=self.store.root,
        )
        return payload

    def resolve_model(self, model: str) -> PackageManifest:
        pkg = find_by_model_string(model, self.packages(), is_ready=self._ready)
        if pkg is None:
            raise HTTPException(status_code=404, detail=f"unknown model: {model}")
        from pantry.policy import PolicyDenied, assert_package_allowed

        try:
            assert_package_allowed(pkg, home=self.store.root, store=self.store)
        except PolicyDenied as e:
            raise HTTPException(
                status_code=403,
                detail={
                    "type": "policy_denied",
                    "message": e.message,
                    "package_id": e.package_id or pkg.id,
                },
            ) from e
        return pkg

def create_app(store: PackageStore, worker_isolation: bool = False) -> FastAPI:
    svc = Service(store, worker_isolation=worker_isolation)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        svc.start_idle_reaper()
        from pantry.fleet import (
            FleetManager,
            fleet_enabled,
            fleet_key,
            get_catalog_url_safe,
            set_fleet,
        )

        fleet_mgr = None
        if fleet_enabled():
            key = fleet_key()
            if not key:
                logger.warning(
                    "PANTRY_FLEET=1 but no PANTRY_FLEET_KEY / PANTRY_API_KEY — fleet discovery not started"
                )
            else:
                bind_host = os.environ.get("PANTRY_HOST", "127.0.0.1")
                bind_port = int(os.environ.get("PANTRY_PORT", "18787"))

                def _fleet_snapshot() -> dict[str, Any]:
                    state = store.read_state(max_age=5.0)
                    mem = memory_snapshot(apply_limits=False, max_age=5.0)
                    device = mem.get("device") if isinstance(mem.get("device"), dict) else {}
                    total = float(
                        device.get("memory_size_bytes")
                        or mem.get("total_bytes")
                        or 0
                    )
                    used = float(mem.get("active_bytes") or mem.get("used_bytes") or 0)
                    free_gb = max(0.0, (total - used) / (1024**3)) if total else 0.0
                    total_gb = total / (1024**3) if total else 0.0
                    manifests = store.list_manifests(max_age=30.0)
                    mods: set[str] = set()
                    for m in manifests[:64]:
                        for x in m.modalities or []:
                            mods.add(str(x))
                    return {
                        "version": __version__,
                        "ram_free_gb": free_gb,
                        "ram_total_gb": total_gb,
                        "packages": len(manifests),
                        "loaded": list(state.get("loaded") or []),
                        "modalities": sorted(mods),
                        "catalog_url": get_catalog_url_safe(),
                    }

                fleet_mgr = FleetManager(
                    home=store.root,
                    bind_host=bind_host,
                    bind_port=bind_port,
                    key=key,
                    local_snapshot=_fleet_snapshot,
                )
                fleet_mgr.start()
                set_fleet(fleet_mgr)
                svc.fleet = fleet_mgr  # type: ignore[attr-defined]

        try:
            yield
        finally:
            if fleet_mgr is not None:
                fleet_mgr.stop()
                set_fleet(None)
            await svc.stop_idle_reaper()

    app = FastAPI(title="pantry", version=__version__, lifespan=lifespan)
    app.state.svc = svc

    # Soft Metal cache/memory caps so serve starts protecting unified RAM immediately.
    app.state.memory_limits = apply_protection_limits()
    # Local browser UIs (Open WebUI, etc.) hit loopback from another origin.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from pantry.auth import (
        auth_required,
        configured_api_key,
        extract_api_key,
        is_public_path,
        key_matches,
    )

    _api_key = configured_api_key()

    @app.middleware("http")
    async def api_key_auth(request: Request, call_next):  # type: ignore[no-untyped-def]
        if _api_key and request.method.upper() != "OPTIONS":
            if not is_public_path(request.url.path):
                provided = extract_api_key(request)
                if not key_matches(provided, _api_key):
                    return JSONResponse(
                        status_code=401,
                        content={
                            "error": {
                                "type": "unauthorized",
                                "message": "missing or invalid API key "
                                "(set Authorization: Bearer <PANTRY_API_KEY> or X-API-Key)",
                            }
                        },
                        headers={"WWW-Authenticate": "Bearer"},
                    )
        return await call_next(request)

    @app.middleware("http")
    async def audit_request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Bind actor/client metadata for audit events; never reads request/response bodies."""
        from pantry.audit import clear_request_context, set_request_context

        actor = (
            request.headers.get("x-pantry-actor")
            or request.headers.get("x-actor")
            or None
        )
        client = request.client.host if request.client else None
        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        set_request_context(actor=actor, client=client, request_id=req_id)
        try:
            response = await call_next(request)
            return response
        finally:
            clear_request_context()

    telemetry = TelemetryCollector(store, svc=svc)
    static_dir = Path(__file__).parent / "static"
    dashboard_path = static_dir / "dashboard.html"
    fonts_dir = static_dir / "fonts"
    if fonts_dir.is_dir():
        from fastapi.staticfiles import StaticFiles

        app.mount("/fonts", StaticFiles(directory=str(fonts_dir)), name="fonts")

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        if dashboard_path.is_file():
            return HTMLResponse(content=dashboard_path.read_text(encoding="utf-8"))
        return HTMLResponse(content="<h1>Pantry Dashboard Not Found</h1>", status_code=404)

    @app.get("/")
    def root(request: Request) -> Any:
        accept = request.headers.get("accept", "")
        if "text/html" in accept and dashboard_path.is_file():
            return HTMLResponse(content=dashboard_path.read_text(encoding="utf-8"))
        return {
            "name": "pantry",
            "version": __version__,
            "dashboard": "/dashboard",
            "monitor": "/v1/monitor/stats",
            "health": "/v1/health",
            "models": "/v1/models",
            "chat": "/v1/chat/completions",
            "responses": "/v1/responses",
            "embeddings": "/v1/embeddings",
            "rerank": "/v1/rerank",
            "images": "/v1/images/generations",
            "audio": "/v1/audio/generations",
            "video": "/v1/video/generations",
            "memory": "/v1/memory",
            "resolve": "/v1/resolve",
            "audit": "/v1/audit",
            "policy": "/v1/policy",
            "peers": "/v1/peers",
            "route": "/v1/route",
            "adapters": "/v1/adapters",
            "shm": "/v1/shm",
            "storage": "/v1/storage",
        }

    @app.get("/v1/monitor/stats")
    def monitor_stats() -> dict[str, Any]:
        try:
            return telemetry.sample()
        except Exception as exc:
            import logging
            logging.getLogger("pantry").exception("Error sampling monitor stats")
            return {"ok": False, "error": str(exc)}

    @app.post("/v1/monitor/reset")
    def monitor_reset(all: bool = False) -> dict[str, Any]:
        TokenMetricsTracker.get().reset_session()
        if all:
            TokenMetricsTracker.get().reset_cumulative()
            RequestLogTracker.get().clear()
            if hasattr(svc, "_persistence"):
                svc._persistence.clear()
            with svc._lock:
                svc._recent_events = [
                    {"time": time.strftime("%H:%M:%S"), "timestamp": time.time(), "message": "Telemetry & stats reset"}
                ]
        return {"ok": True}

    def _fleet_health_summary() -> dict[str, Any]:
        from pantry.fleet import fleet_enabled, get_fleet

        mgr = get_fleet()
        if mgr is None:
            return {"enabled": fleet_enabled(), "peer_count": 0, "peers": []}
        st = mgr.status()
        return {
            "enabled": True,
            "node_id": st.get("node_id"),
            "peer_count": st.get("peer_count", 0),
            "advertise": st.get("advertise"),
        }

    def _router_health_summary() -> dict[str, Any]:
        from pantry.router import router_enabled, router_llm_enabled

        return {
            "enabled": router_enabled(),
            "llm": router_llm_enabled(),
            "aliases": ["chat-auto", "auto"],
        }

    @app.get("/v1/peers")
    def list_peers() -> dict[str, Any]:
        """Fleet peer list (self + discovered). Empty when fleet is disabled."""
        from pantry.fleet import fleet_enabled, get_fleet

        mgr = get_fleet()
        if mgr is None:
            return {
                "enabled": fleet_enabled(),
                "routing": "proxy",
                "trust": "shared_fleet_key",
                "peers": [],
                "message": (
                    "Fleet disabled. Start with PANTRY_FLEET=1 and PANTRY_FLEET_KEY "
                    "(or PANTRY_API_KEY) and bind --host to a LAN address."
                ),
            }
        return mgr.status()

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        loading_info = svc.get_loading_info()
        is_loading = loading_info.get("loading") is not None
        state = store.read_state(max_age=2.0)
        mem = memory_snapshot(apply_limits=False, max_age=2.0)
        cas_stats = store.cas.get_stats(max_age=30.0)
        pkg_count = len(store.list_manifests(max_age=5.0))
        shm_count = 0
        try:
            if store.shm_dir.exists():
                shm_count = len(list(store.shm_dir.glob("*.bin")))
        except Exception:
            pass

        from pantry.auth import auth_required

        return {
            "ok": True,
            "status": "loading" if is_loading else "ok",
            "loading": loading_info.get("loading"),
            "activity": loading_info.get("activity"),
            "name": "pantry",
            "version": __version__,
            "packages": pkg_count,
            "loaded": state.get("loaded", []),
            "home": str(store.root),
            "data": str(store.data_root),
            "auth_required": auth_required(),
            "fleet": _fleet_health_summary(),
            "router": _router_health_summary(),
            "socket": str(store.socket_path) if store.socket_path.exists() else None,
            "shm": {
                "dir": str(store.shm_dir),
                "active_buffers": shm_count,
            },
            "cas": {
                "dir": str(store.cas_dir),
                "total_chunks": cas_stats.get("total_chunks", 0),
                "dedup_ratio": cas_stats.get("dedup_ratio", 1.0),
                "dedup_saved_bytes": cas_stats.get("dedup_saved_bytes", 0),
            },
            "memory": {
                "pressure": mem.get("pressure"),
                "active_bytes": mem.get("active_bytes"),
                "active_human": mem.get("active_human"),
                "peak_bytes": mem.get("peak_bytes"),
                "peak_human": mem.get("peak_human"),
                "cache_bytes": mem.get("cache_bytes"),
                "cache_human": mem.get("cache_human"),
                "metal_available": mem.get("metal_available"),
                "message": mem.get("message"),
                "limits": getattr(app.state, "memory_limits", {}) or mem.get("limits"),
            },
        }

    @app.get("/v1/storage", response_model=StorageStatsResponse)
    def storage_stats() -> dict[str, Any]:
        return store.cas.get_stats()

    @app.post("/v1/storage/prune", response_model=StoragePruneResponse)
    def storage_prune(req: StoragePruneRequest = StoragePruneRequest()) -> dict[str, Any]:
        pruned_count, reclaimed_bytes = store.cas.prune(dry_run=req.dry_run)
        return {
            "ok": True,
            "dry_run": req.dry_run,
            "chunks_pruned": pruned_count,
            "bytes_reclaimed": reclaimed_bytes,
        }

    @app.get("/v1/memory")
    def memory() -> dict[str, Any]:
        snap = memory_snapshot(apply_limits=False)
        snap["limits_at_start"] = getattr(app.state, "memory_limits", {})
        return snap

    @app.post("/v1/memory/clear")
    def memory_clear() -> dict[str, Any]:
        res = clear_metal_cache()
        svc.log_event("Purged unused memory pool caches (Metal / CUDA / GC)")
        return res

    @app.get("/v1/cache/prefix/stats", response_model=PrefixCacheStats)
    def prefix_cache_stats(model: str | None = None) -> PrefixCacheStats:
        from pantry.prefix_cache import PrefixCacheManager

        return PrefixCacheManager.get().stats(model)

    @app.post("/v1/cache/prefix/clear", response_model=PrefixCacheClearResponse)
    def prefix_cache_clear(model: str | None = None) -> PrefixCacheClearResponse:
        from pantry.prefix_cache import PrefixCacheManager

        res = PrefixCacheManager.get().clear(model)
        svc.log_event(f"Cleared prefix KV-cache (reclaimed {res.reclaimed_bytes} bytes)")
        return res

    @app.post("/v1/grammar/validate", response_model=GrammarValidateResponse)
    def grammar_validate(req: GrammarValidateRequest) -> GrammarValidateResponse:
        from pantry.grammar import extract_json_block, repair_truncated_json, validate_json_schema

        raw = req.content
        extracted = extract_json_block(raw)
        repaired_str = repair_truncated_json(extracted) if req.repair else extracted
        repaired_flag = repaired_str != raw.strip()

        try:
            parsed = json.loads(repaired_str)
        except Exception as exc:
            return GrammarValidateResponse(
                valid=False,
                parsed=None,
                repaired=repaired_flag,
                repaired_content=repaired_str if req.repair else None,
                error=f"JSON parse error: {exc}",
            )

        if req.schema_def:
            valid, err = validate_json_schema(parsed, req.schema_def)
            if not valid:
                return GrammarValidateResponse(
                    valid=False,
                    parsed=parsed,
                    repaired=repaired_flag,
                    repaired_content=repaired_str if req.repair else None,
                    error=f"Schema validation error: {err}",
                )

        return GrammarValidateResponse(
            valid=True,
            parsed=parsed,
            repaired=repaired_flag,
            repaired_content=repaired_str if req.repair else None,
            error=None,
        )

    @app.get("/v1/adapters", response_model=AdapterListResponse)
    def list_adapters() -> AdapterListResponse:
        from pantry.lora import LoRAAdapterManager

        adapters = LoRAAdapterManager.get().list_adapters()
        return AdapterListResponse(adapters=adapters)

    @app.post("/v1/adapters/apply", response_model=AdapterApplyResponse)
    def apply_adapter(req: AdapterApplyRequest) -> AdapterApplyResponse:
        from pantry.lora import LoRAAdapterManager

        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        duration_ms = LoRAAdapterManager.get().apply_adapter(pkg.id, req.adapter, req.scale)
        active = LoRAAdapterManager.get().get_active_adapters(pkg.id)
        svc.log_event(f"Applied LoRA adapter '{req.adapter}' to model '{pkg.id}' in {duration_ms:.2f}ms")
        return AdapterApplyResponse(
            ok=True,
            model=pkg.id,
            adapter=req.adapter,
            scale=req.scale,
            swap_duration_ms=duration_ms,
            active_adapters=active,
        )

    @app.post("/v1/adapters/unload", response_model=AdapterUnloadResponse)
    def unload_adapter(req: AdapterUnloadRequest) -> AdapterUnloadResponse:
        from pantry.lora import LoRAAdapterManager

        pkg = svc.resolve_model(req.model)
        unloaded = LoRAAdapterManager.get().unload_adapter(pkg.id, req.adapter)
        svc.log_event(f"Unloaded adapter(s) {unloaded} from model '{pkg.id}'")
        return AdapterUnloadResponse(
            ok=True,
            model=pkg.id,
            unloaded_adapters=unloaded,
        )

    @app.get("/v1/models")
    def models(
        demos: bool = False,
        ready_only: bool = False,
        all_ids: bool = False,
    ) -> dict[str, Any]:
        return {
            "object": "list",
            "data": list_model_entries(
                store,
                include_demos=demos,
                include_unready=not ready_only,
                include_package_ids=all_ids,
            ),
        }

    @app.get("/v1/models/{model:path}")
    def model_retrieve(model: str) -> dict[str, Any]:
        pkg = svc.resolve_model(model)
        ready = store.weights_ready(pkg)
        return {
            "id": model,
            "object": "model",
            "created": int(svc._start_time),
            "owned_by": "pantry",
            "permission": [],
            "root": pkg.id,
            "parent": None,
            "package_id": pkg.id,
            "family": pkg.family,
            "role": pkg.role,
            "modalities": pkg.modalities,
            "quality_tier": pkg.quality_tier.value,
            "context_max": pkg.context_max,
            "weights_ready": ready,
        }

    @app.post("/v1/resolve")
    def resolve_http(req: CapabilityRequest) -> dict[str, Any]:
        return svc.resolve_req(req)

    @app.get("/v1/hub/search")
    def hub_search(
        q: str = "",
        modality: str = "all",
        limit: int = 20,
        source: str = "all",
    ) -> dict[str, Any]:
        from pantry.hardware import get_apple_silicon_device_info
        from pantry.hub import search_hub

        device_info = get_apple_silicon_device_info()
        models = search_hub(query=q, modality=modality, limit=limit, source=source, device_info=device_info)
        return {"models": models}

    @app.get("/v1/hub/details")
    def hub_details(repo_id: str) -> dict[str, Any]:
        from pantry.hardware import get_apple_silicon_device_info
        from pantry.hub import get_model_details

        try:
            device_info = get_apple_silicon_device_info()
            model = get_model_details(repo_id, device_info=device_info)
            return {"model": model}
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Failed to fetch model details: {exc}") from exc

    @app.get("/v1/audit")
    def audit_get(limit: int = 50) -> dict[str, Any]:
        from pantry.audit import audit_status, read_recent

        st = audit_status(store.root)
        return {
            **st,
            "events": read_recent(store.root, limit=limit),
        }

    @app.get("/v1/policy")
    def policy_get() -> dict[str, Any]:
        from pantry.policy import load_active_policy, policy_status

        st = policy_status(store.root)
        out: dict[str, Any] = {
            "active": st.active,
            "issuer": st.issuer,
            "issued_at": st.issued_at,
            "expires_at": st.expires_at,
            "package_count": st.package_count,
            "verified": st.verified,
            "reason": st.reason,
            "deny_count": st.deny_count,
            "policy_path": st.policy_path,
            "packages": [],
        }
        if st.active:
            doc = load_active_policy(store.root)
            if doc is not None:
                out["packages"] = [
                    {
                        "package_id": p.package_id,
                        "family": p.family,
                        "version": p.version,
                        "recipe_sha256": p.recipe_sha256,
                        "blob_count": len(p.blob_sha256),
                    }
                    for p in doc.packages
                ]
        return out

    @app.post("/v1/policy/activate")
    def policy_activate(body: dict[str, Any]) -> dict[str, Any]:
        from pantry.policy import PolicyDenied, activate_from_governance_pack

        package_id = str(body.get("package_id") or "").strip()
        if not package_id:
            raise HTTPException(status_code=400, detail="package_id required")
        try:
            st = activate_from_governance_pack(store, package_id, home=store.root)
            svc.log_event(f"Activated governance policy from {package_id}")
            return {
                "ok": True,
                "active": st.active,
                "issuer": st.issuer,
                "package_count": st.package_count,
                "reason": st.reason,
            }
        except PolicyDenied as e:
            raise HTTPException(
                status_code=403,
                detail={
                    "type": "policy_denied",
                    "message": e.message,
                    "package_id": e.package_id or package_id,
                },
            ) from e

    @app.post("/v1/policy/deactivate")
    def policy_deactivate() -> dict[str, Any]:
        from pantry.policy import deactivate_policy

        deactivate_policy(store.root)
        svc.log_event("Deactivated governance policy (fail-open)")
        return {"ok": True, "active": False}

    @app.get("/v1/packs/intents")
    def pack_intents() -> dict[str, Any]:
        from pantry.hub import get_intent_bindings

        return {"intents": get_intent_bindings(store)}

    @app.post("/v1/packs/rebind")
    def pack_rebind(req: RebindPackBody) -> dict[str, Any]:
        from pantry.hub import rebind_intent_alias

        try:
            target = rebind_intent_alias(store, req.alias, req.package_id, draft_package_id=req.draft_package_id)
            svc.log_event(
                f"Rebound intent '{req.alias}' to '{req.package_id}'"
                + (f" (draft: {req.draft_package_id})" if req.draft_package_id else "")
            )
            return {
                "status": "ok",
                "alias": req.alias,
                "package_id": target.id,
                "draft_package_id": target.runtime.draft_package_id,
                "aliases": target.aliases,
            }
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/packs/rename-alias")
    def pack_rename_alias(req: RenameAliasBody) -> dict[str, Any]:
        from pantry.hub import rename_intent_alias

        try:
            target = rename_intent_alias(store, req.old_alias, req.new_alias)
            svc.log_event(f"Renamed intent alias '{req.old_alias}' to '{req.new_alias}' (bound to {target.id})")
            return {
                "status": "ok",
                "old_alias": req.old_alias,
                "new_alias": req.new_alias,
                "package_id": target.id,
                "aliases": target.aliases,
            }
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/packs/set-draft")
    def pack_set_draft(req: SetDraftBody) -> dict[str, Any]:
        from pantry.hub import set_package_draft

        try:
            target = set_package_draft(store, req.target_package_id, req.draft_package_id)
            svc.log_event(
                f"Updated speculative draft for '{req.target_package_id}' -> '{target.runtime.draft_package_id}'"
            )
            return {
                "status": "ok",
                "target_package_id": target.id,
                "draft_package_id": target.runtime.draft_package_id,
            }
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/packs/create")
    def pack_create(req: CreatePackBody, background_tasks: BackgroundTasks) -> dict[str, Any]:
        from pantry.hub import create_custom_pack

        try:
            manifest = create_custom_pack(store, req.model_dump())
            svc.log_event(f"Created custom model pack: {manifest.id}")
            pull_result = None
            if req.pull_now and manifest.runtime.hf_repo:
                def _bg_pull() -> None:
                    try:
                        pull_package(store, manifest.id)
                    except Exception:  # noqa: BLE001, S110
                        pass
                background_tasks.add_task(_bg_pull)
                pull_result = "download_started"

            return {
                "status": "ok",
                "package": manifest.model_dump(),
                "pull": pull_result,
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/packs/{package_id:path}")
    def pack_delete(package_id: str, purge: bool = True) -> dict[str, Any]:
        from pantry.hub import delete_custom_pack

        try:
            svc.runtimes.unload(package_id)
            deleted = delete_custom_pack(store, package_id, purge_hf_cache=purge)
            svc.log_event(f"Deleted model pack: {package_id}")
            return {"status": "ok", "deleted": package_id, "success": deleted, "purged_weights": purge}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/pull")
    async def pull(req: PullBody) -> Any:
        from pantry.policy import PolicyDenied

        pkg_id = req.package_id
        if not req.stream:
            from pantry.audit import emit as audit_emit

            try:
                res = await asyncio.to_thread(pull_package, store, pkg_id)
                resolved_id = res.get("package_id") if isinstance(res, dict) else pkg_id
                svc.touch_model(str(resolved_id or pkg_id))
                svc.log_event(f"Pulled model package: {pkg_id}")
                audit_emit(
                    "pull",
                    outcome="success",
                    package_id=str(resolved_id or pkg_id),
                    model=pkg_id,
                    status=200,
                    home=store.root,
                )
                return res
            except PolicyDenied as e:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "type": "policy_denied",
                        "message": e.message,
                        "package_id": e.package_id or pkg_id,
                    },
                ) from e
            except PullError as e:
                audit_emit(
                    "pull",
                    outcome="error",
                    package_id=pkg_id,
                    model=pkg_id,
                    status=400,
                    detail=e.message,
                    home=store.root,
                )
                raise HTTPException(status_code=400, detail=e.message) from e

        async def _stream_pull_events() -> AsyncIterator[str]:
            queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def _callback(evt: dict[str, Any]) -> None:
                loop.call_soon_threadsafe(queue.put_nowait, evt)

            def _safe_put(item: Any) -> None:
                try:
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    pass

            def _worker() -> None:
                from pantry.audit import emit as audit_emit

                try:
                    pull_package(store, pkg_id, progress_callback=_callback)
                    svc.touch_model(pkg_id)
                    svc.log_event(f"Pulled model package: {pkg_id}")
                    audit_emit(
                        "pull",
                        outcome="success",
                        package_id=pkg_id,
                        model=pkg_id,
                        status=200,
                        home=store.root,
                    )
                    _safe_put(None)
                except PolicyDenied as exc:
                    _safe_put(
                        {
                            "status": "error",
                            "package_id": pkg_id,
                            "error": exc.message,
                            "type": "policy_denied",
                        }
                    )
                    _safe_put(None)
                except Exception as exc:
                    err_msg = exc.message if hasattr(exc, "message") else str(exc)
                    _safe_put({"status": "error", "package_id": pkg_id, "error": err_msg})
                    _safe_put(None)

            threading.Thread(target=_worker, daemon=True).start()

            while True:
                item = await queue.get()
                if item is None:
                    break
                yield f"data: {json.dumps(item)}\n\n"
                if item.get("status") in {"ready", "error"}:
                    break

        return StreamingResponse(_stream_pull_events(), media_type="text/event-stream")

    @app.get("/v1/pull/{package_id:path}")
    def pull_status(package_id: str) -> dict[str, Any]:
        man = store.load_manifest(package_id)
        if man is None:
            raise HTTPException(status_code=404, detail=f"package not found: {package_id}")
        is_ready = store.weights_ready(man)
        weights_path = store.resolve_weights_path(man)
        return {
            "package_id": man.id,
            "status": "ready" if is_ready else "not_pulled",
            "weights_ready": is_ready,
            "weights_path": str(weights_path) if weights_path else None,
            "hf_repo": man.runtime.hf_repo,
        }


    @app.post("/v1/load")
    def load(req: LoadBody) -> dict[str, Any]:
        pkg = store.load_manifest(req.package_id)
        if pkg is None:
            try:
                pkg = svc.resolve_model(req.package_id)
            except Exception:
                pkg = None
        if pkg is None:
            from pantry.hub import is_hf_repo_id, register_hf_repo

            if is_hf_repo_id(req.package_id):
                pkg = register_hf_repo(store, req.package_id)
        
        if pkg is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"unknown package: {req.package_id}; expected a Pantry package ID or a HuggingFace repo ID (e.g. 'owner/repository id')"
                ),
            )

        from pantry.policy import PolicyDenied, assert_package_allowed

        try:
            assert_package_allowed(pkg, home=store.root, store=store)
        except PolicyDenied as e:
            raise HTTPException(
                status_code=403,
                detail={
                    "type": "policy_denied",
                    "message": e.message,
                    "package_id": e.package_id or pkg.id,
                },
            ) from e

        from pantry.audit import emit as audit_emit

        target_id = pkg.id
        svc.touch_model(target_id)
        store.mark_loaded(target_id, pin=req.pin)
        svc.log_event(f"Loaded model into memory: {target_id}")
        audit_emit(
            "load",
            outcome="success",
            package_id=target_id,
            model=target_id,
            status=200,
            home=store.root,
        )
        return {
            "ok": True,
            "loaded": store.read_state().get("loaded", []),
            "package_id": target_id,
            "note": "weights warm on first chat completion or generation",
        }

    @app.post("/v1/unload")
    def unload(req: UnloadBody = UnloadBody()) -> dict[str, Any]:
        from pantry.audit import emit as audit_emit

        target_id = req.package_id or req.id
        if target_id:
            pkg = store.load_manifest(target_id)
            if pkg is None:
                try:
                    pkg = svc.resolve_model(target_id)
                except Exception:
                    pkg = None
            if pkg is not None:
                target_id = pkg.id
            store.mark_unloaded(target_id)
            svc.log_event(f"Unloaded model from memory: {target_id}")
            audit_emit(
                "unload",
                outcome="success",
                package_id=target_id,
                model=target_id,
                status=200,
                home=store.root,
            )
        else:
            state = store.read_state()
            for pid in list(state.get("loaded", [])):
                store.mark_unloaded(pid)
            svc.log_event("Unloaded all models from memory")
            audit_emit(
                "unload",
                outcome="success",
                package_id=None,
                model="all",
                status=200,
                detail="unloaded_all",
                home=store.root,
            )
        svc.runtimes.unload(target_id)
        return {
            "ok": True,
            "unloaded": target_id or "all",
            "loaded": store.read_state().get("loaded", []),
        }

    @app.post("/v1/completions")
    async def text_completions(req: TextCompleteRequest) -> Any:
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_text_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=f"package {pkg.id} is not a text/code completion model",
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.for_manifest(pkg)
        prompt = req.prompt_text()
        stops = req.effective_stops()
        usage_info: dict[str, Any] = {}

        async def _complete_text() -> str:
            with svc.tracking_load(pkg.id, "Generating code/text completion…", modality="text"):
                return await runtime.complete_text(
                    pkg,
                    prompt,
                    suffix=req.suffix,
                    max_tokens=req.max_tokens,
                    temperature=req.temperature,
                    stop=stops,
                    usage=usage_info,
                )

        if not req.stream:
            t0 = time.time()
            try:
                text = await svc.scheduler.run(
                    req.priority,
                    _complete_text,
                    modality="text",
                    model=req.model,
                    description="Generating code/text completion…",
                )
                duration_s = max(0.01, time.time() - t0)
                usage = usage_info if usage_info else {
                    "prompt_tokens": max(1, len(prompt.split())),
                    "completion_tokens": max(1, len(text.split())),
                    "total_tokens": max(2, len(prompt.split()) + len(text.split())),
                }
                TokenMetricsTracker.get().record_completion(
                    model=req.model,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    decode_duration_s=duration_s,
                    prefill_ms=max(1.0, duration_s * 200.0),
                    context_limit=getattr(pkg, "context_max", 4096),
                    model_params_b=getattr(pkg, "params_b", 3.0),
                )
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=usage.get("prompt_tokens", 0),
                    tokens_out=usage.get("completion_tokens", 0),
                    duration_ms=int(duration_s * 1000),
                    status=200,
                )
                return {
                    "id": f"cmpl-{uuid.uuid4().hex[:12]}",
                    "object": "text_completion",
                    "created": int(time.time()),
                    "model": req.model,
                    "system_fingerprint": "fp_pantry_mlx",
                    "choices": [
                        {
                            "text": text,
                            "index": 0,
                            "logprobs": None,
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                }
            except Exception as exc:
                dur_ms = int(max(0.01, time.time() - t0) * 1000)
                st = getattr(exc, "status_code", 500)
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=0,
                    tokens_out=0,
                    duration_ms=dur_ms,
                    status=st,
                )
                raise

        async def text_event_stream() -> AsyncIterator[bytes]:
            cid = f"cmpl-{uuid.uuid4().hex[:12]}"
            created = int(time.time())
            t_stream_start = time.time()
            stream_usage: dict[str, Any] = {}
            svc.active_streams += 1
            assembled: list[str] = []

            async def _locked_text_stream() -> AsyncIterator[str]:
                async with svc.scheduler.hold(req.priority, modality="text", model=req.model, description="Streaming code/text completion…"):
                    with svc.tracking_load(pkg.id, "Streaming code/text completion…", modality="text"):
                        async for chunk in runtime.stream_text(
                            pkg,
                            prompt,
                            suffix=req.suffix,
                            max_tokens=req.max_tokens,
                            temperature=req.temperature,
                            stop=stops,
                            usage=stream_usage,
                        ):
                            yield chunk

            try:
                async for piece in _locked_text_stream():
                    if not piece:
                        continue
                    assembled.append(piece)
                    payload = {
                        "id": cid,
                        "object": "text_completion",
                        "created": created,
                        "model": req.model,
                        "system_fingerprint": "fp_pantry_mlx",
                        "choices": [
                            {
                                "text": piece,
                                "index": 0,
                                "logprobs": None,
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(payload)}\n\n".encode()

                full_text = "".join(assembled)
                usage = stream_usage if stream_usage else {
                    "prompt_tokens": max(1, len(prompt.split())),
                    "completion_tokens": max(1, len(full_text.split())),
                    "total_tokens": max(2, len(prompt.split()) + len(full_text.split())),
                }
                duration_s = max(0.01, time.time() - t_stream_start)
                TokenMetricsTracker.get().record_completion(
                    model=req.model,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    decode_duration_s=duration_s,
                    prefill_ms=max(1.0, duration_s * 200.0),
                    context_limit=getattr(pkg, "context_max", 4096),
                    model_params_b=getattr(pkg, "params_b", 3.0),
                )
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=usage.get("prompt_tokens", 0),
                    tokens_out=usage.get("completion_tokens", 0),
                    duration_ms=int(duration_s * 1000),
                    status=200,
                )
                done = {
                    "id": cid,
                    "object": "text_completion",
                    "created": created,
                    "model": req.model,
                    "system_fingerprint": "fp_pantry_mlx",
                    "choices": [{"text": "", "index": 0, "logprobs": None, "finish_reason": "stop"}],
                    "usage": usage,
                }
                yield f"data: {json.dumps(done)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except Exception as exc:
                dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                st = getattr(exc, "status_code", 500)
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=0,
                    tokens_out=0,
                    duration_ms=dur_ms,
                    status=st,
                )
                err_payload = {
                    "error": {
                        "message": str(exc) or "Text completion generation error",
                        "type": "server_error",
                        "code": st,
                    }
                }
                yield f"data: {json.dumps(err_payload)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            finally:
                svc.active_streams = max(0, svc.active_streams - 1)

        return StreamingResponse(text_event_stream(), media_type="text/event-stream")

    @app.post("/v1/route")
    async def route_preview(req: CompleteRequest) -> dict[str, Any]:
        """Classify chat complexity and show which soft alias pantry would use (no generation)."""
        from pantry.router import route_chat_request, router_enabled, should_route_model

        if not should_route_model(req.model) and not router_enabled():
            return {
                "routed": False,
                "message": "Pass model chat-auto (or set PANTRY_ROUTER=1 for chat-standard).",
                "model": req.model,
            }
        decision = await route_chat_request(
            svc,
            model=req.model,
            messages=req.messages,
            has_tools=bool(req.tools),
        )
        return {"routed": True, "decision": decision.to_dict()}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, req: CompleteRequest) -> Any:
        route_decision = None
        route_headers: dict[str, str] = {}
        effective_model = req.model
        from pantry.router import (
            resolve_routed_package,
            route_chat_request,
            should_route_model,
        )

        if should_route_model(req.model) and request.headers.get("x-pantry-router", "1") != "0":
            route_decision = await route_chat_request(
                svc,
                model=req.model,
                messages=req.messages,
                has_tools=bool(req.tools),
            )
            effective_model = route_decision.alias
            if route_decision.prefer_speculative and not req.prefer_speculative:
                req.prefer_speculative = True
            try:
                pkg = resolve_routed_package(svc, route_decision)
            except LookupError as e:
                raise HTTPException(status_code=404, detail=str(e)) from e
            route_headers = {
                "X-Pantry-Route-Complexity": route_decision.complexity,
                "X-Pantry-Route-Alias": route_decision.alias,
                "X-Pantry-Route-Method": route_decision.method,
                "X-Pantry-Route-Package": pkg.id,
            }
        else:
            pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_text_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a chat/text model "
                    f"(modalities={pkg.modalities}); use /v1/images/generations for image_gen"
                ),
            )
        # Transparent fleet proxy: when weights missing locally (or X-Pantry-Route: fleet),
        # forward the whole request to a peer. No model sharding.
        if request.headers.get("x-pantry-fleet-hop") != "1":
            from pantry.fleet import get_fleet, proxy_request

            fleet = get_fleet()
            route = (request.headers.get("x-pantry-route") or "auto").strip().lower()
            weights_ok = store.weights_ready(pkg)
            want_fleet = fleet is not None and route not in {"local", "off", "0", "false"}
            need_proxy = want_fleet and ((not weights_ok) or route in {"fleet", "peer", "remote"})
            if need_proxy and fleet is not None:
                peer = fleet.best_peer_for(
                    package_id=pkg.id,
                    modality="text",
                    min_ram_gb=float(getattr(pkg, "ram_gb_min", 0) or 0),
                )
                if peer is not None:
                    body = json.loads(req.model_dump_json())
                    # Peer should run the already-chosen package, not re-route.
                    body["model"] = pkg.id
                    from pantry.fleet import proxy_stream as fleet_proxy_stream

                    if req.stream:
                        try:
                            status, hdrs, chunks = await fleet_proxy_stream(
                                peer,
                                "POST",
                                "/v1/chat/completions",
                                json_body=body,
                            )
                        except RuntimeError as e:
                            raise HTTPException(status_code=502, detail=str(e)) from e
                        return StreamingResponse(
                            chunks,
                            media_type=hdrs.get("content-type") or "text/event-stream",
                            headers={"X-Pantry-Fleet-Peer": peer.base_url},
                        )
                    status, hdrs, content = await proxy_request(
                        peer,
                        "POST",
                        "/v1/chat/completions",
                        json_body=body,
                    )
                    if status >= 400:
                        raise HTTPException(
                            status_code=status,
                            detail={
                                "message": "fleet peer request failed",
                                "peer": peer.base_url,
                                "body": content.decode("utf-8", errors="replace")[:500],
                            },
                        )
                    return Response(
                        content=content,
                        status_code=status,
                        media_type=hdrs.get("content-type") or "application/json",
                        headers={"X-Pantry-Fleet-Peer": peer.base_url},
                    )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.for_manifest(pkg)
        want_spec = (
            bool(req.prefer_speculative)
            or req.model.strip() in {"chat-fast", "chat-speculative"}
            or req.draft_model is not None
        )
        from pantry.runtime import resolve_draft_path

        draft_path, draft_id = resolve_draft_path(
            store, pkg, prefer_speculative=want_spec, draft_model=req.draft_model
        )
        speculative = draft_path is not None
        req_adapters = req.adapters or ([req.adapter] if req.adapter else None)
        stops = req.effective_stops()
        usage_info: dict[str, Any] = {}

        async def _complete() -> str:
            with svc.tracking_load(pkg.id, "Generating chat response…", modality="text"):
                return await runtime.complete(
                    pkg,
                    req.messages,
                    max_tokens=req.effective_max_tokens(),
                    temperature=req.temperature,
                    prefer_speculative=want_spec,
                    draft_model=req.draft_model,
                    num_draft_tokens=req.num_draft_tokens,
                    prefer_prefix_cache=req.prefer_prefix_cache,
                    prefill_step_size=req.prefill_step_size,
                    usage=usage_info,
                    tools=req.tools,
                    tool_choice=req.tool_choice,
                    response_format=req.response_format,
                    adapters=req_adapters,
                    stop=stops,
                )

        if not req.stream:
            t0 = time.time()
            try:
                text = await svc.scheduler.run(req.priority, _complete, modality="text", model=req.model, description="Generating chat response…")
                duration_s = max(0.01, time.time() - t0)
                tool_calls = _parse_tool_calls(text, tools=req.tools, tool_choice=req.tool_choice) if (req.tools or req.tool_choice) else None
                from pantry.grammar import StrictToolCallGuard

                clean_content = StrictToolCallGuard.extract_clean_content(text, tool_calls) if tool_calls else text
                if not tool_calls and req.response_format:
                    clean_content = StrictToolCallGuard.enforce_response_format(text, req.response_format)

                reasoning_content = None
                if "<think>" in text and "</think>" in text:
                    think_match = re.search(r"<think>(.*?)</think>", text, re.DOTALL)
                    if think_match:
                        reasoning_content = think_match.group(1).strip()

                message_obj: dict[str, Any] = {
                    "role": "assistant",
                    "content": clean_content if not tool_calls else (clean_content or None),
                }
                if tool_calls:
                    message_obj["tool_calls"] = tool_calls
                if reasoning_content:
                    message_obj["reasoning_content"] = reasoning_content
                finish_reason = "tool_calls" if tool_calls else "stop"

                usage = usage_info if usage_info else _estimate_usage(pkg, req.messages, text)
                cached_tokens = 0
                if "prompt_tokens_details" in usage and isinstance(usage["prompt_tokens_details"], dict):
                    cached_tokens = int(usage["prompt_tokens_details"].get("cached_tokens", 0))
                else:
                    usage["prompt_tokens_details"] = {"cached_tokens": 0}

                prefill_ms = float(usage.get("prefill_ms", 0.0))
                if prefill_ms <= 0.0:
                    p_tok = usage.get("prompt_tokens", 0)
                    c_tok = usage.get("completion_tokens", 0)
                    if p_tok + c_tok > 0:
                        prefill_ms = max(1.0, round((duration_s * 1000.0) * (p_tok / (p_tok + c_tok * 3.5)), 1))
                    else:
                        prefill_ms = max(1.0, round(duration_s * 1000.0 * 0.2, 1))

                TokenMetricsTracker.get().record_completion(
                    model=req.model,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    decode_duration_s=duration_s,
                    prefill_ms=prefill_ms,
                    context_limit=getattr(pkg, "context_max", 4096),
                    model_params_b=getattr(pkg, "params_b", 3.0),
                )
                TokenMetricsTracker.get().record_prefix_cache(
                    cached_tokens=cached_tokens,
                    hit=cached_tokens > 0,
                    saved_ms=cached_tokens * 0.05,
                )
                if speculative:
                    spec_info = usage.get("speculative") if isinstance(usage.get("speculative"), dict) else None
                    if spec_info:
                        TokenMetricsTracker.get().record_speculative(
                            draft_tokens=spec_info.get("draft_tokens", 0),
                            accepted_tokens=spec_info.get("accepted_tokens", 0),
                        )
                    else:
                        c_tok = usage.get("completion_tokens", 0)
                        TokenMetricsTracker.get().record_speculative(
                            draft_tokens=c_tok * 2,
                            accepted_tokens=int(c_tok * 1.5),
                        )
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=usage.get("prompt_tokens", 0),
                    tokens_out=usage.get("completion_tokens", 0),
                    duration_ms=int(duration_s * 1000),
                    status=200,
                )
                res: dict[str, Any] = {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": effective_model if route_decision else req.model,
                    "package_id": pkg.id,
                    "system_fingerprint": "fp_pantry_mlx",
                    "speculative": speculative,
                    "draft_package_id": draft_id,
                    "choices": [
                        {
                            "index": 0,
                            "message": message_obj,
                            "finish_reason": finish_reason,
                        }
                    ],
                    "usage": usage,
                }
                if req_adapters:
                    res["adapters"] = req_adapters
                if speculative and isinstance(usage.get("speculative"), dict):
                    res["speculative_details"] = usage["speculative"]
                if route_decision is not None:
                    res["pantry_route"] = route_decision.to_dict()
                if route_headers:
                    return JSONResponse(content=res, headers=route_headers)
                return res
            except Exception as exc:
                dur_ms = int(max(0.01, time.time() - t0) * 1000)
                st = getattr(exc, "status_code", 500)
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=0,
                    tokens_out=0,
                    duration_ms=dur_ms,
                    status=st,
                )
                raise

        async def event_stream() -> AsyncIterator[bytes]:
            cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
            created = int(time.time())
            t_stream_start = time.time()
            first_token_time: float | None = None
            assembled: list[str] = []
            stream_usage: dict[str, Any] = {}
            svc.active_streams += 1
            stream_model_name = effective_model if route_decision else req.model

            async def _locked_stream() -> AsyncIterator[str]:
                async with svc.scheduler.hold(req.priority, modality="text", model=stream_model_name, description="Streaming chat response…"):
                    with svc.tracking_load(pkg.id, "Streaming chat response…", modality="text"):
                        async for chunk in runtime.stream(
                            pkg,
                            req.messages,
                            max_tokens=req.effective_max_tokens(),
                            temperature=req.temperature,
                            prefer_speculative=want_spec,
                            draft_model=req.draft_model,
                            num_draft_tokens=req.num_draft_tokens,
                            prefer_prefix_cache=req.prefer_prefix_cache,
                            prefill_step_size=req.prefill_step_size,
                            usage=stream_usage,
                            tools=req.tools,
                            tool_choice=req.tool_choice,
                            response_format=req.response_format,
                            adapters=req_adapters,
                        ):
                            yield chunk

            try:
                want_tools = bool(req.tools or req.tool_choice)
                # Always stream token deltas live. When tools are enabled we still
                # emit content as it arrives (so the UI isn't stuck on a spinner);
                # tool_calls are parsed and emitted once the stream completes.
                if route_decision is not None:
                    meta = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": stream_model_name,
                        "pantry_route": route_decision.to_dict(),
                        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(meta)}\n\n".encode()
                async for piece in _locked_stream():
                    if not piece:
                        continue
                    if first_token_time is None:
                        first_token_time = time.time()
                    assembled.append(piece)
                    payload = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": stream_model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": piece},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(payload)}\n\n".encode()

                full_text = "".join(assembled)
                tool_calls = (
                    _parse_tool_calls(full_text, tools=req.tools, tool_choice=req.tool_choice)
                    if want_tools
                    else None
                )
                finish_reason = "tool_calls" if tool_calls else "stop"

                if want_tools and tool_calls:
                    delta_tool_calls = [
                        {
                            "index": i,
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["function"]["name"],
                                "arguments": tc["function"]["arguments"],
                            },
                        }
                        for i, tc in enumerate(tool_calls)
                    ]
                    payload = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": req.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "tool_calls": delta_tool_calls},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(payload)}\n\n".encode()

                usage = stream_usage if stream_usage else _estimate_usage(pkg, req.messages, full_text)
                cached_tokens = 0
                if "prompt_tokens_details" in usage and isinstance(usage["prompt_tokens_details"], dict):
                    cached_tokens = int(usage["prompt_tokens_details"].get("cached_tokens", 0))
                else:
                    usage["prompt_tokens_details"] = {"cached_tokens": 0}

                duration_s = max(0.01, time.time() - t_stream_start)
                prefill_ms = 0.0
                if first_token_time is not None:
                    prefill_ms = max(0.1, round((first_token_time - t_stream_start) * 1000.0, 1))
                elif duration_s > 0:
                    prefill_ms = max(0.1, round(duration_s * 1000.0 * 0.15, 1))

                TokenMetricsTracker.get().record_completion(
                    model=req.model,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    decode_duration_s=duration_s,
                    prefill_ms=prefill_ms,
                    context_limit=getattr(pkg, "context_max", 4096),
                    model_params_b=getattr(pkg, "params_b", 3.0),
                )
                TokenMetricsTracker.get().record_prefix_cache(
                    cached_tokens=cached_tokens,
                    hit=cached_tokens > 0,
                    saved_ms=cached_tokens * 0.05,
                )
                if speculative:
                    spec_info = usage.get("speculative") if isinstance(usage.get("speculative"), dict) else None
                    if spec_info:
                        TokenMetricsTracker.get().record_speculative(
                            draft_tokens=spec_info.get("draft_tokens", 0),
                            accepted_tokens=spec_info.get("accepted_tokens", 0),
                        )
                    else:
                        c_tok = usage.get("completion_tokens", 0)
                        TokenMetricsTracker.get().record_speculative(
                            draft_tokens=c_tok * 2,
                            accepted_tokens=int(c_tok * 1.5),
                        )
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=usage.get("prompt_tokens", 0),
                    tokens_out=usage.get("completion_tokens", 0),
                    duration_ms=int(duration_s * 1000),
                    status=200,
                )
                done = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    "usage": usage,
                    "speculative": speculative,
                    "draft_package_id": draft_id,
                }
                if speculative and isinstance(usage.get("speculative"), dict):
                    done["speculative_details"] = usage["speculative"]
                yield f"data: {json.dumps(done)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except Exception as exc:
                dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                st = getattr(exc, "status_code", 500)
                RequestLogTracker.get().record_request(
                    model=req.model,
                    tokens_in=0,
                    tokens_out=0,
                    duration_ms=dur_ms,
                    status=st,
                )
                err_payload = {
                    "error": {
                        "message": str(exc) or "Chat completion generation error",
                        "type": "server_error",
                        "code": st,
                    }
                }
                yield f"data: {json.dumps(err_payload)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            finally:
                svc.active_streams = max(0, svc.active_streams - 1)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers=route_headers or None,
        )

    @app.get("/v1/speculative/pairs")
    def speculative_pairs() -> dict[str, Any]:
        from pantry.hardware import get_apple_silicon_device_info
        from pantry.memory import get_available_unified_dram
        from pantry.resolve import discover_speculative_pairs

        ceiling_gb = get_available_unified_dram() / (1024.0**3)
        dev_info = get_apple_silicon_device_info()
        pairs = discover_speculative_pairs(
            store.list_manifests(),
            is_ready=store.weights_ready,
            dynamic_ceiling_gb=ceiling_gb,
            chip_name=dev_info.get("device_name"),
        )
        return {
            "object": "list",
            "dynamic_ceiling_gb": ceiling_gb,
            "chip_name": dev_info.get("device_name", "Apple Silicon"),
            "data": [p.model_dump() for p in pairs],
        }

    @app.post("/v1/speculative/benchmark")
    async def speculative_benchmark(req: SpeculativeBenchmarkRequest) -> SpeculativeBenchmarkResponse:
        from pantry.hardware import get_apple_silicon_device_info
        from pantry.memory import get_available_unified_dram
        from pantry.resolve import find_by_model_string

        target_pkg = store.load_manifest(req.target_model)
        if target_pkg is None:
            target_pkg = find_by_model_string(
                req.target_model, store.list_manifests(), is_ready=store.weights_ready
            )
        if target_pkg is None:
            raise HTTPException(status_code=404, detail=f"Target model '{req.target_model}' not found")
        if not store.weights_ready(target_pkg):
            raise HTTPException(status_code=409, detail=f"Weights not pulled for target '{target_pkg.id}'")

        draft_model_str = req.draft_model or target_pkg.runtime.draft_package_id
        draft_pkg = None
        if draft_model_str:
            draft_pkg = store.load_manifest(draft_model_str)
            if draft_pkg is None:
                draft_pkg = find_by_model_string(
                    draft_model_str, store.list_manifests(), is_ready=store.weights_ready
                )
        if draft_pkg is None:
            fam = (target_pkg.family or "").lower()
            candidates = [
                p
                for p in store.list_manifests()
                if p.id != target_pkg.id
                and "text" in p.modalities
                and (p.family or "").lower() == fam
                and (p.ram_gb_min or 0) < (target_pkg.ram_gb_min or 0)
                and store.weights_ready(p)
            ]
            if candidates:
                candidates.sort(
                    key=lambda p: (
                        0 if p.quality_tier == QualityTier.compact else 1,
                        p.ram_gb_min,
                    )
                )
                draft_pkg = candidates[0]

        if draft_pkg is None:
            raise HTTPException(
                status_code=400,
                detail=f"No compatible ready draft model found for '{target_pkg.id}'",
            )
        if not store.weights_ready(draft_pkg):
            raise HTTPException(
                status_code=409,
                detail=f"Weights not pulled for draft model '{draft_pkg.id}'",
            )

        rt = svc.runtimes.for_manifest(target_pkg)
        messages = [ChatMessage(role="user", content=req.prompt)]

        u_standalone: dict[str, Any] = {}
        t0 = time.perf_counter()
        with svc.tracking_load(target_pkg.id, "Benchmarking standalone target model…", modality="text"):
            await rt.complete(
                target_pkg,
                messages,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                prefer_speculative=False,
                usage=u_standalone,
            )
        dur_standalone = max(0.001, time.perf_counter() - t0)
        c_standalone = u_standalone.get("completion_tokens", 0)
        tps_standalone = round(c_standalone / dur_standalone, 2)

        u_spec: dict[str, Any] = {}
        t1 = time.perf_counter()
        with svc.tracking_load(
            target_pkg.id,
            f"Benchmarking speculative decoding (+{draft_pkg.id})…",
            modality="text",
        ):
            await rt.complete(
                target_pkg,
                messages,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                prefer_speculative=True,
                draft_model=draft_pkg.id,
                num_draft_tokens=req.num_draft_tokens,
                usage=u_spec,
            )
        dur_spec = max(0.001, time.perf_counter() - t1)
        c_spec = u_spec.get("completion_tokens", 0)
        tps_spec = round(c_spec / dur_spec, 2)
        speedup = round(tps_spec / tps_standalone if tps_standalone > 0 else 1.0, 2)

        spec_data = u_spec.get("speculative") or {}
        acc_tokens = spec_data.get("accepted_tokens", 0)
        drafted_tokens = spec_data.get("draft_tokens", c_spec * req.num_draft_tokens)
        acc_rate = spec_data.get("acceptance_rate", round(acc_tokens / max(1, drafted_tokens), 3))

        dev_info = get_apple_silicon_device_info()
        ceiling_gb = get_available_unified_dram() / (1024.0**3)

        return SpeculativeBenchmarkResponse(
            target_model=req.target_model,
            draft_model=draft_pkg.id,
            target_package_id=target_pkg.id,
            draft_package_id=draft_pkg.id,
            standalone_tokens=c_standalone,
            standalone_duration_s=round(dur_standalone, 3),
            standalone_tps=tps_standalone,
            speculative_tokens=c_spec,
            speculative_duration_s=round(dur_spec, 3),
            speculative_tps=tps_spec,
            speedup=speedup,
            accepted_tokens=acc_tokens,
            draft_tokens=drafted_tokens,
            acceptance_rate=acc_rate,
            hardware_chip=dev_info.get("device_name", "Apple Silicon"),
            dynamic_ceiling_gb=ceiling_gb,
        )

    @app.post("/v1/responses")
    async def responses(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"invalid JSON: {e}") from e

        model = body.get("model")
        if not model:
            raise HTTPException(status_code=400, detail="model is required")

        messages: list[ChatMessage] = []
        instructions = body.get("instructions")
        if instructions:
            messages.append(ChatMessage(role="system", content=str(instructions)))

        raw_input = body.get("input")
        if raw_input is None:
            raw_input = body.get("messages")

        if isinstance(raw_input, str):
            messages.append(ChatMessage(role="user", content=raw_input))
        elif isinstance(raw_input, list):
            for item in raw_input:
                if isinstance(item, str):
                    messages.append(ChatMessage(role="user", content=item))
                elif isinstance(item, dict):
                    role = item.get("role") or ("user" if item.get("type") == "message" else "user")
                    content = item.get("content", "")
                    if isinstance(content, list):
                        parts: list[str] = []
                        for part in content:
                            if isinstance(part, str):
                                parts.append(part)
                            elif isinstance(part, dict) and "text" in part:
                                parts.append(str(part.get("text") or ""))
                        content = "".join(parts)
                    messages.append(ChatMessage(role=str(role), content=content))
        elif raw_input is not None:
            messages.append(ChatMessage(role="user", content=str(raw_input)))

        if not messages:
            raise HTTPException(status_code=400, detail="input or messages required")

        max_tokens = body.get("max_output_tokens") or body.get("max_tokens")
        complete_req = CompleteRequest(
            model=model,
            messages=messages,
            stream=bool(body.get("stream", False)),
            temperature=body.get("temperature"),
            max_tokens=max_tokens,
            priority=body.get("priority", "interactive"),
            tools=body.get("tools"),
            tool_choice=body.get("tool_choice"),
        )

        pkg = svc.resolve_model(complete_req.model)
        if not _is_text_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=f"package {pkg.id} is not a chat/text model (modalities={pkg.modalities})",
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.for_manifest(pkg)
        want_spec = bool(complete_req.prefer_speculative) or complete_req.model.strip() in {
            "chat-fast",
            "chat-speculative",
        }
        from pantry.runtime import resolve_draft_path

        draft_path, draft_id = resolve_draft_path(
            store, pkg, prefer_speculative=want_spec
        )
        speculative = draft_path is not None
        usage_info: dict[str, int] = {}
        resp_id = f"resp_{uuid.uuid4().hex[:16]}"
        msg_id = f"msg_{uuid.uuid4().hex[:12]}"
        created = int(time.time())

        if not complete_req.stream:
            async def _complete() -> str:
                with svc.tracking_load(pkg.id, "Generating chat response…", modality="text"):
                    return await runtime.complete(
                        pkg,
                        complete_req.messages,
                        max_tokens=complete_req.effective_max_tokens(),
                        temperature=complete_req.temperature,
                        prefer_speculative=want_spec,
                        usage=usage_info,
                        tools=complete_req.tools,
                    )

            text = await svc.scheduler.run(
                complete_req.priority,
                _complete,
                modality="text",
                model=complete_req.model,
                description="Generating chat response…",
            )
            usage = usage_info if usage_info else _estimate_usage(pkg, complete_req.messages, text)
            return {
                "id": resp_id,
                "object": "response",
                "created_at": created,
                "status": "completed",
                "model": complete_req.model,
                "speculative": speculative,
                "draft_package_id": draft_id,
                "output": [
                    {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": text,
                            }
                        ],
                    }
                ],
                "usage": usage,
            }

        async def responses_event_stream() -> AsyncIterator[bytes]:
            assembled: list[str] = []
            stream_usage: dict[str, int] = {}
            t_stream_start = time.time()
            svc.active_streams += 1

            async def _locked_stream() -> AsyncIterator[str]:
                async with svc.scheduler.hold(
                    complete_req.priority,
                    modality="text",
                    model=complete_req.model,
                    description="Streaming chat response…",
                ):
                    with svc.tracking_load(pkg.id, "Streaming chat response…", modality="text"):
                        async for chunk in runtime.stream(
                            pkg,
                            complete_req.messages,
                            max_tokens=complete_req.effective_max_tokens(),
                            temperature=complete_req.temperature,
                            prefer_speculative=want_spec,
                            usage=stream_usage,
                            tools=complete_req.tools,
                        ):
                            yield chunk

            try:
                seq = 0
                async for piece in _locked_stream():
                    if not piece:
                        continue
                    assembled.append(piece)
                    seq += 1
                    payload = {
                        "type": "response.output_text.delta",
                        "delta": piece,
                        "sequence_number": seq,
                        "item_id": msg_id,
                        "output_index": 0,
                        "content_index": 0,
                        "choices": [{"index": 0, "delta": {"content": piece}}],
                    }
                    yield f"event: response.output_text.delta\ndata: {json.dumps(payload)}\n\n".encode()

                full_text = "".join(assembled)
                usage = stream_usage if stream_usage else _estimate_usage(pkg, complete_req.messages, full_text)
                dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                RequestLogTracker.get().record_request(
                    model=complete_req.model,
                    tokens_in=usage.get("prompt_tokens", 0),
                    tokens_out=usage.get("completion_tokens", 0),
                    duration_ms=dur_ms,
                    status=200,
                )

                done_payload = {
                    "type": "response.output_text.done",
                    "text": full_text,
                    "item_id": msg_id,
                    "output_index": 0,
                    "content_index": 0,
                }
                yield f"event: response.output_text.done\ndata: {json.dumps(done_payload)}\n\n".encode()

                completed_payload = {
                    "type": "response.completed",
                    "response": {
                        "id": resp_id,
                        "object": "response",
                        "created_at": created,
                        "status": "completed",
                        "model": complete_req.model,
                        "output": [
                            {
                                "id": msg_id,
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": full_text,
                                    }
                                ],
                            }
                        ],
                        "usage": usage,
                    },
                }
                yield f"event: response.completed\ndata: {json.dumps(completed_payload)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except Exception as exc:
                dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                st = getattr(exc, "status_code", 500)
                RequestLogTracker.get().record_request(
                    model=complete_req.model,
                    tokens_in=0,
                    tokens_out=0,
                    duration_ms=dur_ms,
                    status=st,
                )
                raise
            finally:
                svc.active_streams = max(0, svc.active_streams - 1)

        return StreamingResponse(responses_event_stream(), media_type="text/event-stream")

    @app.post("/v1/embeddings")
    async def embeddings(req: EmbeddingRequest) -> dict[str, Any]:
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_embed_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not an embed model "
                    f"(modalities={pkg.modalities}); use /v1/chat/completions for chat"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.embed_runtime(pkg)
        inputs = [req.input] if isinstance(req.input, str) else list(req.input)

        def _run_embed() -> tuple[list[list[float]], dict[str, int]]:
            return runtime.embed(pkg, inputs)

        embeddings_data, usage = await svc.scheduler.run(
            req.priority,
            lambda: asyncio.to_thread(_run_embed),
            modality="embed",
            model=req.model,
            description="Generating embeddings…",
        )
        TokenMetricsTracker.get().record_embeddings(
            model=req.model,
            tokens=usage.get("total_tokens", 0),
        )

        data_items = [
            {
                "object": "embedding",
                "index": i,
                "embedding": vec,
            }
            for i, vec in enumerate(embeddings_data)
        ]
        return {
            "object": "list",
            "data": data_items,
            "model": req.model,
            "usage": usage,
        }

    @app.post("/v1/rerank", response_model=RerankResponse)
    async def rerank(req: RerankRequest) -> RerankResponse:
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_rerank_package(pkg) and "demo" not in (pkg.family or "").lower():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a rerank/cross-encoder model "
                    f"(modalities={pkg.modalities}); use /v1/embeddings for embeddings or /v1/chat/completions for chat"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )

        runtime = svc.runtimes.rerank_runtime(pkg)


        doc_strings: list[str] = []
        for d in req.documents:
            if isinstance(d, str):
                doc_strings.append(d)
            elif isinstance(d, dict):
                doc_strings.append(str(d.get("text") or d.get("content") or ""))
            else:
                doc_strings.append(str(d))

        t0 = time.time()

        def _run_rerank() -> tuple[list[tuple[int, float]], dict[str, int]]:
            return runtime.rank(pkg, req.query, doc_strings)

        scored_pairs, usage = await svc.scheduler.run(
            req.priority,
            lambda: asyncio.to_thread(_run_rerank),
            modality="rerank",
            model=req.model,
            description="Ranking candidate documents…",
        )
        duration_s = max(0.01, time.time() - t0)

        TokenMetricsTracker.get().record_rerank(
            model=req.model,
            documents_count=len(doc_strings),
            tokens=usage.get("total_tokens", 0),
        )
        RequestLogTracker.get().record_request(
            model=req.model,
            tokens_in=usage.get("input_tokens", 0),
            tokens_out=0,
            duration_ms=int(duration_s * 1000),
            status=200,
        )

        limit = req.top_n if (req.top_n is not None and req.top_n > 0) else len(scored_pairs)
        results: list[RerankResultItem] = []
        for idx, score in scored_pairs[:limit]:
            doc_obj = None
            if req.return_documents:
                raw_doc = req.documents[idx]
                doc_obj = {"text": raw_doc} if isinstance(raw_doc, str) else dict(raw_doc)
            results.append(RerankResultItem(index=idx, relevance_score=score, document=doc_obj))

        return RerankResponse(
            id=f"rerank-{uuid.uuid4().hex[:12]}",
            results=results,
            meta=RerankMeta(
                billed_units=RerankMetaBilledUnits(search_units=max(1, len(doc_strings) // 100 or 1)),
                tokens=RerankMetaTokens(
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                ),
            ),
        )

    @app.post("/v1/images/generations")
    async def images_generations(
        req: ImageGenerateRequest, request: Request
    ) -> Any:
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_image_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not an image_gen model "
                    f"(modalities={pkg.modalities})"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.image_runtime(pkg)

        want_stream = req.stream or request.headers.get("accept", "").lower() == "text/event-stream"
        want_shm = (req.response_format or "").lower() == "shm" or request.headers.get("x-pantry-transport", "").lower() == "shm"
        want_ignore_swap = (
            req.ignore_swap
            or request.headers.get("x-pantry-ignore-swap", "").lower() in {"1", "true", "yes"}
            or os.environ.get("PANTRY_IGNORE_SWAP", "").lower() in {"1", "true", "yes"}
        )
        effective_adapters = req.adapters or ([req.adapter] if req.adapter else None)
        effective_scales = req.adapter_scales or ([req.scale] if req.scale is not None else None)

        if want_stream:
            async def _stream_generator() -> AsyncIterator[str]:
                queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
                loop = asyncio.get_running_loop()
                t_stream_start = time.time()
                svc.active_streams += 1

                def _on_step(step: int, total: int, preview_bytes: bytes | None, width: int, height: int) -> None:
                    step_payload: dict[str, Any] = {
                        "type": "step",
                        "step": step,
                        "total": total,
                        "width": width,
                        "height": height,
                    }
                    if preview_bytes:
                        if want_shm:
                            desc = store.shm.allocate(
                                preview_bytes,
                                format="png",
                                prefix="step",
                                metadata={"step": step, "total": total, "width": width, "height": height},
                            )
                            step_payload["shm"] = desc.to_dict()
                        else:
                            step_payload["b64_json"] = base64.b64encode(preview_bytes).decode("ascii")
                    loop.call_soon_threadsafe(queue.put_nowait, ("step", step_payload))

                def _worker_fn() -> list[dict]:
                    with svc.tracking_load(pkg.id, "Generating image / loading weights…", modality="image"):
                        return runtime.generate(
                            pkg,
                            prompt=req.prompt,
                            size=req.size,
                            n=req.n,
                            response_format=req.response_format,
                            seed=req.seed,
                            num_inference_steps=req.steps,
                            guidance=req.guidance,
                            negative_prompt=req.negative_prompt,
                            step_callback=_on_step,
                            ignore_swap=want_ignore_swap,
                            adapters=effective_adapters,
                            adapter_scales=effective_scales,
                        )

                async def _worker_task() -> None:
                    try:
                        async def _sched_call() -> list[dict]:
                            return await asyncio.to_thread(_worker_fn)
                        gen_data = await svc.scheduler.run(
                            req.priority,
                            _sched_call,
                            modality="image",
                            model=req.model,
                            description="Generating image / diffusion steps…",
                        )
                        if want_shm:
                            for item in gen_data:
                                img_path = Path(item["path"]) if "path" in item else None
                                if img_path and img_path.is_file():
                                    raw_bytes = img_path.read_bytes()
                                    desc = store.shm.allocate(
                                        raw_bytes,
                                        format="png",
                                        prefix="img",
                                        metadata={
                                            "width": item.get("width"),
                                            "height": item.get("height"),
                                        },
                                    )
                                    item["shm"] = desc.to_dict()
                                    item.pop("b64_json", None)
                        loop.call_soon_threadsafe(queue.put_nowait, ("done", gen_data))
                    except Exception as exc:
                        logger.exception("Image generation background worker failed: %s", exc)
                        loop.call_soon_threadsafe(queue.put_nowait, ("error", exc))

                task = asyncio.create_task(_worker_task())
                try:
                    while True:
                        kind, payload = await queue.get()
                        if kind == "step":
                            yield f"event: step\ndata: {json.dumps(payload)}\n\n"
                        elif kind == "done":
                            dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                            TokenMetricsTracker.get().record_image_generation(
                                model=req.model,
                                count=req.n or 1,
                                duration_ms=dur_ms,
                            )
                            RequestLogTracker.get().record_request(
                                model=req.model,
                                tokens_in=0,
                                tokens_out=0,
                                duration_ms=dur_ms,
                                status=200,
                            )
                            done_payload = {
                                "type": "done",
                                "created": int(time.time()),
                                "model": req.model,
                                "package_id": pkg.id,
                                "data": payload,
                            }
                            yield f"event: done\ndata: {json.dumps(done_payload)}\n\n"
                            break
                        elif kind == "error":
                            dur_ms = int(max(0.01, time.time() - t_stream_start) * 1000)
                            RequestLogTracker.get().record_request(
                                model=req.model,
                                tokens_in=0,
                                tokens_out=0,
                                duration_ms=dur_ms,
                                status=500,
                            )
                            if isinstance(payload, Exception):
                                err_msg = str(payload)
                                err_type = payload.__class__.__name__
                            elif isinstance(payload, dict):
                                err_msg = str(payload.get("message", payload))
                                err_type = str(payload.get("type", "RuntimeError"))
                            else:
                                err_msg = str(payload)
                                err_type = "RuntimeError"
                            err_payload = {
                                "type": "error",
                                "error": {
                                    "message": err_msg,
                                    "type": err_type,
                                },
                                "message": err_msg,
                            }
                            yield f"event: error\ndata: {json.dumps(err_payload)}\n\n"
                            break
                    await task
                finally:
                    svc.active_streams = max(0, svc.active_streams - 1)

            return StreamingResponse(_stream_generator(), media_type="text/event-stream")

        def _gen_fn() -> list[dict]:
            with svc.tracking_load(pkg.id, "Generating image / loading weights…"):
                return runtime.generate(
                    pkg,
                    prompt=req.prompt,
                    size=req.size,
                    n=req.n,
                    response_format=req.response_format,
                    seed=req.seed,
                    num_inference_steps=req.steps,
                    guidance=req.guidance,
                    negative_prompt=req.negative_prompt,
                    ignore_swap=want_ignore_swap,
                    adapters=effective_adapters,
                    adapter_scales=effective_scales,
                )

        async def _gen() -> list[dict]:
            return await asyncio.to_thread(_gen_fn)

        t0 = time.time()
        try:
            data = await svc.scheduler.run(req.priority, _gen, modality="image")
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            TokenMetricsTracker.get().record_image_generation(
                model=req.model,
                count=req.n or 1,
                duration_ms=dur_ms,
            )
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=200,
            )
        except RuntimeError as e:
            # Preflight / Metal hints — surface as 503 so Sink shows the message
            # instead of a bare ASGI 500.
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=503,
            )
            raise HTTPException(status_code=503, detail=str(e)) from e
        except Exception as exc:
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            st = getattr(exc, "status_code", 500)
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=st,
            )
            raise

        if want_shm:
            for item in data:
                img_path = Path(item["path"]) if "path" in item else None
                if img_path and img_path.is_file():
                    raw_bytes = img_path.read_bytes()
                    desc = store.shm.allocate(
                        raw_bytes,
                        format="png",
                        prefix="img",
                        metadata={
                            "width": item.get("width"),
                            "height": item.get("height"),
                        },
                    )
                    item["shm"] = desc.to_dict()
                    if (req.response_format or "").lower() == "shm":
                        item.pop("b64_json", None)

        return {
            "created": int(time.time()),
            "model": req.model,
            "package_id": pkg.id,
            "data": data,
        }

    @app.post("/v1/audio/generations")
    async def audio_generations(
        req: AudioGenerateRequest, request: Request
    ) -> dict[str, Any]:
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_music_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a music model "
                    f"(modalities={pkg.modalities})"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.music_runtime(pkg)

        def _audio_fn() -> list[dict]:
            with svc.tracking_load(pkg.id, "Generating music / loading weights…", modality="audio"):
                return runtime.generate(
                    pkg,
                    prompt=req.prompt,
                    duration_seconds=req.duration_seconds,
                    response_format=req.response_format,
                )

        async def _gen() -> list[dict]:
            return await asyncio.to_thread(_audio_fn)

        data = await svc.scheduler.run(
            req.priority,
            _gen,
            modality="audio",
            model=req.model,
            description="Generating music / rendering audio…",
        )

        want_shm = (req.response_format or "").lower() == "shm" or request.headers.get("x-pantry-transport", "").lower() == "shm"
        if want_shm:
            for item in data:
                aud_path = Path(item["path"]) if "path" in item else None
                if aud_path and aud_path.is_file():
                    raw_bytes = aud_path.read_bytes()
                    desc = store.shm.allocate(
                        raw_bytes,
                        format="wav",
                        prefix="aud",
                        metadata={
                            "sample_rate": item.get("sample_rate"),
                            "duration_seconds": item.get("duration_seconds"),
                        },
                    )
                    item["shm"] = desc.to_dict()
                    if (req.response_format or "").lower() == "shm":
                        item.pop("b64_json", None)

        return {
            "created": int(time.time()),
            "model": req.model,
            "package_id": pkg.id,
            "data": data,
        }

    @app.post("/v1/video/generations")
    async def video_generations(
        req: VideoGenerateRequest, request: Request
    ) -> dict[str, Any]:
        t0 = time.time()
        prompt_snippet = (req.prompt or "").strip().replace("\n", " ")
        if len(prompt_snippet) > 60:
            prompt_snippet = prompt_snippet[:57] + "…"
        print(
            f"[pantry.server] POST /v1/video/generations: model='{req.model}' prompt='{prompt_snippet}' "
            f"dims={req.width}x{req.height} frames={req.frames} fps={req.fps} "
            f"has_image={bool(req.image)} audio={bool(req.include_audio)}",
            flush=True,
        )
        pkg = svc.resolve_model(req.model)
        svc.touch_model(pkg.id)
        if not _is_video_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a video model "
                    f"(modalities={pkg.modalities})"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )
        runtime = svc.runtimes.video_runtime(pkg)

        def _video_fn() -> list[dict]:
            with svc.tracking_load(pkg.id, "Generating video / rendering frames…", modality="video"):
                return runtime.generate(
                    pkg,
                    prompt=req.prompt,
                    negative_prompt=req.negative_prompt or "",
                    width=req.width,
                    height=req.height,
                    frames=req.frames,
                    fps=req.fps,
                    steps=req.steps,
                    guidance=req.guidance,
                    seed=req.seed,
                    response_format=req.response_format,
                    image=req.image,
                    image_strength=req.image_strength,
                    include_audio=req.include_audio,
                )

        async def _gen() -> list[dict]:
            return await asyncio.to_thread(_video_fn)

        try:
            data = await svc.scheduler.run(req.priority, _gen, modality="video", model=req.model, description="Generating video / rendering frames…")
            elapsed = round(time.time() - t0, 2)
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            TokenMetricsTracker.get().record_video_generation(
                model=req.model,
                count=1,
                duration_ms=dur_ms,
                frames=req.frames,
                video_seconds=req.frames / max(1, req.fps),
            )
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=200,
            )
            print(
                f"[pantry.server] POST /v1/video/generations completed successfully in {elapsed}s for '{pkg.id}'",
                flush=True,
            )
        except (ValueError, RuntimeError) as err:
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=400,
            )
            raise HTTPException(status_code=400, detail=str(err)) from err
        except HTTPException as exc:
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=exc.status_code,
            )
            raise
        except Exception as exc:
            dur_ms = int(max(0.01, time.time() - t0) * 1000)
            RequestLogTracker.get().record_request(
                model=req.model,
                tokens_in=0,
                tokens_out=0,
                duration_ms=dur_ms,
                status=500,
            )
            raise exc

        want_shm = (req.response_format or "").lower() == "shm" or request.headers.get("x-pantry-transport", "").lower() == "shm"
        if want_shm:
            for item in data:
                vid_path = Path(item["path"]) if "path" in item else None
                if vid_path and vid_path.is_file():
                    raw_bytes = vid_path.read_bytes()
                    desc = store.shm.allocate(
                        raw_bytes,
                        format="mp4",
                        prefix="vid",
                        metadata={
                            "width": item.get("width"),
                            "height": item.get("height"),
                            "frames": item.get("frames"),
                            "fps": item.get("fps"),
                            "duration_seconds": item.get("duration_seconds"),
                        },
                    )
                    item["shm"] = desc.to_dict()
                    if (req.response_format or "").lower() == "shm":
                        item.pop("b64_json", None)

        return {
            "created": int(time.time()),
            "model": req.model,
            "package_id": pkg.id,
            "data": data,
        }

    @app.get("/v1/shm/{key}")
    async def get_shm(key: str) -> Response:
        store.shm.cleanup()
        path = store.shm.resolve(key)
        if path is None:
            raise HTTPException(status_code=404, detail=f"shared memory buffer not found: {key}")
        data = path.read_bytes()
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "X-Pantry-SHM-Key": key,
                "X-Pantry-SHM-Path": str(path),
                "Content-Length": str(len(data)),
            },
        )

    @app.delete("/v1/shm/{key}")
    async def delete_shm(key: str) -> dict[str, Any]:
        released = store.shm.release(key)
        if not released:
            raise HTTPException(status_code=404, detail=f"shared memory buffer not found: {key}")
        return {"ok": True, "key": key}

    @app.post("/v1/audio/transcriptions")
    async def audio_transcriptions(
        file: UploadFile = File(...),
        model: str = Form(...),
        language: str | None = Form(None),
        prompt: str | None = Form(None),
        response_format: str = Form("json"),
        temperature: float | None = Form(None),
        timestamp_granularities: list[str] | None = Form(None),
    ) -> Any:
        pkg = svc.resolve_model(model)
        svc.touch_model(pkg.id)
        if not _is_stt_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a speech-to-text model "
                    f"(modalities={pkg.modalities})"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )

        from pantry.audio_runtime import (
            format_srt,
            format_vtt,
        )

        runtime = svc.runtimes.audio_runtime(pkg)

        import shutil
        import tempfile

        suffix = Path(file.filename or "audio.wav").suffix or ".wav"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = Path(tmp.name)
            try:
                shutil.copyfileobj(file.file, tmp)
            finally:
                file.file.close()

        word_timestamps = bool(timestamp_granularities and "word" in timestamp_granularities)

        async def _transcribe() -> dict[str, Any]:
            try:
                with svc.tracking_load(pkg.id, "Transcribing audio / loading model…", modality="stt"):
                    return await asyncio.to_thread(
                        runtime.transcribe,
                        pkg,
                        audio_path=tmp_path,
                        language=language,
                        prompt=prompt,
                        temperature=temperature,
                        word_timestamps=word_timestamps,
                        original_filename=file.filename,
                    )
            finally:
                tmp_path.unlink(missing_ok=True)

        t0 = time.time()
        result = await svc.scheduler.run(
            "interactive",
            _transcribe,
            modality="stt",
            model=model,
            description="Transcribing audio…",
        )
        dur_ms = int(max(0.01, time.time() - t0) * 1000)
        audio_dur = 0.0
        for seg in result.get("segments", []):
            if isinstance(seg, dict) and "end" in seg:
                try:
                    audio_dur = max(audio_dur, float(seg["end"]))
                except Exception:
                    pass
        if audio_dur == 0.0:
            audio_dur = max(1.0, len(result.get("text", "").split()) * 0.4)
        TokenMetricsTracker.get().record_audio_transcription(
            model=model,
            audio_seconds=audio_dur,
            duration_ms=dur_ms,
        )
        RequestLogTracker.get().record_request(
            model=model,
            tokens_in=0,
            tokens_out=0,
            duration_ms=dur_ms,
            status=200,
        )

        fmt = (response_format or "json").lower().strip()
        if fmt == "text":
            return PlainTextResponse(result.get("text", ""))
        if fmt == "vtt":
            return PlainTextResponse(
                format_vtt(result.get("segments", [])),
                media_type="text/vtt",
            )
        if fmt == "srt":
            return PlainTextResponse(
                format_srt(result.get("segments", [])),
                media_type="text/plain",
            )
        if fmt == "verbose_json":
            return result
        return {"text": result.get("text", "")}

    @app.post("/v1/audio/translations")
    async def audio_translations(
        file: UploadFile = File(...),
        model: str = Form(...),
        prompt: str | None = Form(None),
        response_format: str = Form("json"),
        temperature: float | None = Form(None),
    ) -> Any:
        pkg = svc.resolve_model(model)
        svc.touch_model(pkg.id)
        if not _is_stt_package(pkg):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"package {pkg.id} is not a speech-to-text model "
                    f"(modalities={pkg.modalities})"
                ),
            )
        if not store.weights_ready(pkg):
            raise HTTPException(
                status_code=409,
                detail=f"weights not pulled for {pkg.id}; run: pantry pull {pkg.id}",
            )

        from pantry.audio_runtime import (
            format_srt,
            format_vtt,
        )

        runtime = svc.runtimes.audio_runtime(pkg)

        import shutil
        import tempfile

        suffix = Path(file.filename or "audio.wav").suffix or ".wav"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = Path(tmp.name)
            try:
                shutil.copyfileobj(file.file, tmp)
            finally:
                file.file.close()

        async def _translate() -> dict[str, Any]:
            try:
                with svc.tracking_load(pkg.id, "Translating audio / loading model…", modality="stt"):
                    return await asyncio.to_thread(
                        runtime.transcribe,
                        pkg,
                        audio_path=tmp_path,
                        language=None,
                        prompt=prompt,
                        temperature=temperature,
                        word_timestamps=False,
                        original_filename=file.filename,
                        task="translate",
                    )
            finally:
                tmp_path.unlink(missing_ok=True)

        t0 = time.time()
        result = await svc.scheduler.run(
            "interactive",
            _translate,
            modality="stt",
            model=model,
            description="Translating audio…",
        )
        dur_ms = int(max(0.01, time.time() - t0) * 1000)
        audio_dur = 0.0
        for seg in result.get("segments", []):
            if isinstance(seg, dict) and "end" in seg:
                try:
                    audio_dur = max(audio_dur, float(seg["end"]))
                except Exception:
                    pass
        if audio_dur == 0.0:
            audio_dur = max(1.0, len(result.get("text", "").split()) * 0.4)
        TokenMetricsTracker.get().record_audio_transcription(
            model=model,
            audio_seconds=audio_dur,
            duration_ms=dur_ms,
        )
        RequestLogTracker.get().record_request(
            model=model,
            tokens_in=0,
            tokens_out=0,
            duration_ms=dur_ms,
            status=200,
        )

        fmt = (response_format or "json").lower().strip()
        if fmt == "text":
            return PlainTextResponse(result.get("text", ""))
        if fmt == "vtt":
            return PlainTextResponse(
                format_vtt(result.get("segments", [])),
                media_type="text/vtt",
            )
        if fmt == "srt":
            return PlainTextResponse(
                format_srt(result.get("segments", [])),
                media_type="text/plain",
            )
        if fmt == "verbose_json":
            return result
        return {"text": result.get("text", "")}

    @app.exception_handler(HTTPException)
    async def http_exc_handler(_req: Any, exc: HTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": {"message": exc.detail}})

    spa_path = (
        Path(__file__).parent.parent.parent / "pantry-app" / "dist" / "index.html"
    )

    @app.get("/{path:path}")
    async def spa_fallback(request: Request) -> HTMLResponse:
        if spa_path.is_file():
            return HTMLResponse(content=spa_path.read_text(encoding="utf-8"))
        return HTMLResponse(content="<h1>Not Found</h1>", status_code=404)

    return app
