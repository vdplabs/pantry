import re
import time

from pantry.schemas import PackageManifest
from pantry.store import PackageStore

_MODELS_CACHE: dict[tuple, tuple[float, list[dict]]] = {}

_PREFIXES = ("local.", "vdplabs.")
_SUFFIXES = (
    ".standard.v1",
    ".compact.v1",
    ".extreme.v1",
    ".balanced.v1",
    ".v1",
)


def humanize_package_id(package_id: str) -> str:
    """Strip registry noise from a package id → short OpenAI-style model name."""
    pid = (package_id or "").strip()
    if not pid:
        return pid
    lower = pid.lower()
    for prefix in _PREFIXES:
        if lower.startswith(prefix):
            pid = pid[len(prefix) :]
            lower = pid.lower()
            break
    for suffix in _SUFFIXES:
        if lower.endswith(suffix):
            pid = pid[: -len(suffix)]
            break
    # Collapse accidental double separators from stripping.
    pid = re.sub(r"[._-]{2,}", "-", pid).strip("._-")
    return pid or package_id


def short_model_label(manifest: PackageManifest) -> str:
    """Short user-facing label: first alias, else a humanized package id."""
    for alias in manifest.aliases:
        trimmed = (alias or "").strip()
        if trimmed:
            return trimmed
    return humanize_package_id(manifest.id)


def preferred_model_id(manifest: PackageManifest) -> str:
    """User-facing model id for OpenAI ``/v1/models``.

    Prefer the first alias. Alias-less local packs get a humanized id so
    external UIs (Open WebUI, Cursor, etc.) aren't flooded with
    ``local.*.standard.v1`` strings. Full package ids remain in
    ``package_id`` and still resolve.
    """
    return short_model_label(manifest)


def list_model_entries(
    store: PackageStore,
    *,
    include_demos: bool = False,
    include_unready: bool = True,
    include_package_ids: bool = False,
    max_age: float = 3.0,
) -> list[dict]:
    """Build OpenAI-style model rows — one primary id per package by default."""
    cache_key = (str(store.root), include_demos, include_unready, include_package_ids)
    now = time.time()
    if max_age > 0 and cache_key in _MODELS_CACHE:
        cached_at, cached_data = _MODELS_CACHE[cache_key]
        if now - cached_at < max_age:
            return [dict(x) for x in cached_data]

    # First pass: compute preferred ids and detect collisions among humanized names.
    candidates: list[tuple[PackageManifest, bool, str]] = []
    seen: dict[str, int] = {}
    for p in store.list_manifests():
        primary_runtime = (p.runtime.primary or "").lower()
        is_echo = "echo" in primary_runtime or "demo" in p.family.lower()
        mods = {m.lower() for m in (p.modalities or [])}
        if (p.role or "").lower() == "governance" or "governance" in mods:
            # Governance packs are activated via `pantry policy`, not /v1/models.
            continue
        if not include_demos and (not p.listable or (is_echo and "video" not in p.modalities)):
            continue
        ready = store.weights_ready(p)
        if not include_unready and not ready:
            continue
        primary = preferred_model_id(p)
        candidates.append((p, ready, primary))
        seen[primary] = seen.get(primary, 0) + 1

    data: list[dict] = []
    for p, ready, primary in candidates:
        # On collision between humanized ids, fall back to the full package id.
        if seen.get(primary, 0) > 1 and primary != p.id and not p.aliases:
            primary = p.id
        row = {
            "id": primary,
            "object": "model",
            "owned_by": "pantry",
            "package_id": p.id,
            "label": primary,
            "aliases": list(p.aliases),
            "role": p.role,
            "modalities": p.modalities,
            "quality_tier": p.quality_tier.value,
            "family": p.family,
            "template_family": p.template_family,
            "runtime": p.runtime.primary,
            "weights_ready": ready,
            "params_b": p.params_b,
            "ram_gb_min": p.ram_gb_min,
            "ram_gb_comfortable": p.ram_gb_comfortable,
            "context_max": p.context_max,
        }
        data.append(row)
        if include_package_ids and p.id != primary:
            data.append(
                {
                    "id": p.id,
                    "object": "model",
                    "owned_by": "pantry",
                    "package_id": p.id,
                    "label": primary,
                    "root": primary,
                    "role": p.role,
                    "modalities": p.modalities,
                    "weights_ready": ready,
                }
            )
    _MODELS_CACHE[cache_key] = (now, data)
    return data
