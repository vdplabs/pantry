from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path

from pantry.schemas import PackageManifest


class PackageStore:
    """Package library: small metadata under ``root``, heavy bytes under ``data_root``.

    When ``data_root`` is omitted it equals ``root`` (single-directory layout).
    Split roots let Macs keep manifests/state on the internal SSD while blobs
    and HF/MLX weight trees live on an external volume (``PANTRY_DATA``).
    """

    def __init__(self, root: Path, data_root: Path | None = None) -> None:
        self.root = root
        self._explicit_data_root = data_root is not None
        self.data_root = (data_root or root).resolve()
        self.blobs = self.data_root / "blobs"
        self.packages = self.root / "packages"
        self.state_path = self.root / "state.json"
        self._manifests_cache: tuple[float, list[PackageManifest]] | None = None
        self._state_cache: tuple[float, dict] | None = None
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.packages.mkdir(parents=True, exist_ok=True)

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.packages.mkdir(parents=True, exist_ok=True)
        if not self.state_path.exists():
            self._write_state({"loaded": [], "pinned": []})

    @property
    def artifacts_dir(self) -> Path:
        return self.data_root / "artifacts"

    @property
    def shm_dir(self) -> Path:
        d = self.data_root / "shm"
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)
        except OSError:
            pass
        return d

    @property
    def cas_dir(self) -> Path:
        d = self.data_root / "cas"
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)
        except OSError:
            pass
        return d

    @property
    def cas(self):
        from pantry.cas import CasManager

        return CasManager(self.cas_dir)

    def recipe_path(self, package_id: str) -> Path:
        safe = package_id.replace("/", "__")
        return self.package_dir(safe) / "recipe.json"

    def load_recipe(self, package_id: str):
        from pantry.recipe import PackageRecipe

        p = self.recipe_path(package_id)
        if not p.is_file():
            return None
        try:
            return PackageRecipe.load(p)
        except Exception:
            return None

    def ingest_package_into_cas(self, package_id: str, weights_dir: Path, *, store_chunks: bool = False):
        from pantry.recipe import RecipeAssembler

        recipe = RecipeAssembler.build_recipe(package_id, weights_dir, self.cas, store_chunks=store_chunks)
        recipe.save(self.recipe_path(package_id))
        return recipe

    def materialize_package(self, package_id: str, dest_dir: Path | None = None) -> Path:
        from pantry.policy import PolicyDenied, assert_package_allowed
        from pantry.recipe import RecipeAssembler

        recipe = self.load_recipe(package_id)
        if recipe is None:
            raise FileNotFoundError(f"no recipe.json found for package {package_id}")
        man = self.load_manifest(package_id)
        if man is not None:
            try:
                assert_package_allowed(
                    man,
                    recipe_sha256=recipe.content_digest(),
                    home=self.root,
                    store=self,
                )
            except PolicyDenied:
                raise
        target = dest_dir or self.weights_dir(package_id)
        RecipeAssembler.materialize_recipe(recipe, target, self.cas)
        return target

    @property
    def shm(self):
        from pantry.shm import ShmManager

        return ShmManager(self.shm_dir)

    @property
    def socket_path(self) -> Path:
        import os

        env = os.environ.get("PANTRY_SOCKET")
        if env:
            return Path(env).expanduser().resolve()
        candidate = self.root / "pantry.sock"
        # On Darwin, AF_UNIX sun_path cannot exceed 104 bytes. If root is deeply nested,
        # fallback to a user-isolated path in /tmp with 0600 permissions.
        if len(str(candidate).encode("utf-8")) >= 100:
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            return Path(f"/tmp/pantry_{uid}.sock")
        return candidate

    def _write_state(self, state: dict) -> None:
        self._state_cache = (time.time(), dict(state))
        self.state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def read_state(self, max_age: float = 2.0) -> dict:
        now = time.time()
        if self._state_cache is not None and (now - self._state_cache[0]) < max_age:
            return dict(self._state_cache[1])
        if not self.state_path.exists():
            res = {"loaded": [], "pinned": []}
            self._state_cache = (now, res)
            return dict(res)
        res = json.loads(self.state_path.read_text(encoding="utf-8"))
        self._state_cache = (now, res)
        return dict(res)

    def put_blob(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        dest = self.blobs / digest
        if not dest.exists():
            dest.write_bytes(data)
        return digest

    def has_blob(self, sha256: str) -> bool:
        return (self.blobs / sha256).is_file()

    def package_dir(self, package_id: str) -> Path:
        safe = package_id.replace("/", "__")
        return self.packages / safe

    def write_manifest(self, manifest: PackageManifest) -> Path:
        self._manifests_cache = None
        d = self.package_dir(manifest.id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "manifest.json"
        path.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return path

    def load_manifest(self, package_id: str) -> PackageManifest | None:
        path = self.package_dir(package_id) / "manifest.json"
        if not path.is_file():
            return None
        return PackageManifest.model_validate_json(path.read_text(encoding="utf-8"))

    def list_manifests(self, max_age: float = 5.0) -> list[PackageManifest]:
        now = time.time()
        if self._manifests_cache is not None and (now - self._manifests_cache[0]) < max_age:
            return list(self._manifests_cache[1])
        out: list[PackageManifest] = []
        if not self.packages.exists():
            self._manifests_cache = (now, out)
            return out
        for child in sorted(self.packages.iterdir()):
            man = child / "manifest.json"
            if man.is_file():
                try:
                    out.append(PackageManifest.model_validate_json(man.read_text(encoding="utf-8")))
                except Exception:
                    pass
        self._manifests_cache = (now, out)
        return list(out)

    def install_manifest_file(self, src: Path) -> PackageManifest:
        data = src.read_text(encoding="utf-8")
        manifest = PackageManifest.model_validate_json(data)
        self.write_manifest(manifest)
        # Copy any sibling files listed as blobs into CAS when present next to manifest.
        src_dir = src.parent
        for blob in manifest.blobs:
            candidate = src_dir / blob.path
            if candidate.is_file():
                digest = self.put_blob(candidate.read_bytes())
                if blob.sha256 and blob.sha256 != digest:
                    raise ValueError(
                        f"blob hash mismatch for {blob.path}: manifest={blob.sha256} got={digest}"
                    )
        # Governance packs ship signed policy + trust keys alongside the manifest.
        dest = self.package_dir(manifest.id)
        for sub in ("policy", "trust"):
            src_sub = src_dir / sub
            if src_sub.is_dir():
                dst_sub = dest / sub
                if dst_sub.exists():
                    shutil.rmtree(dst_sub)
                shutil.copytree(src_sub, dst_sub)
        readme = src_dir / "README.md"
        if readme.is_file():
            shutil.copyfile(readme, dest / "README.md")
        return manifest

    def seed_from_catalog(self, catalog_dir: Path, overwrite: bool = False) -> list[str]:
        installed: list[str] = []
        if not catalog_dir.is_dir():
            return installed
        for man in sorted(catalog_dir.glob("*/manifest.json")):
            try:
                candidate = PackageManifest.model_validate_json(man.read_text(encoding="utf-8"))
                if not overwrite and self.load_manifest(candidate.id) is not None:
                    continue
                m = self.install_manifest_file(man)
                installed.append(m.id)
            except Exception:
                continue
        return installed

    def mark_loaded(self, package_id: str, *, pin: bool = False) -> None:
        state = self.read_state()
        loaded = list(dict.fromkeys([*state.get("loaded", []), package_id]))
        pinned = list(state.get("pinned", []))
        if pin and package_id not in pinned:
            pinned.append(package_id)
        self._write_state({"loaded": loaded, "pinned": pinned})

    def mark_unloaded(self, package_id: str) -> None:
        state = self.read_state()
        loaded = [p for p in state.get("loaded", []) if p != package_id]
        pinned = [p for p in state.get("pinned", []) if p != package_id]
        self._write_state({"loaded": loaded, "pinned": pinned})

    def weights_dir(self, package_id: str) -> Path:
        safe = package_id.replace("/", "__")
        return self.data_root / "packages" / safe / "weights"

    def hf_cache_roots(self) -> list[Path]:
        """Return unique Hugging Face cache roots in search order.

        See ``find_hf_snapshot()`` for details.
        """
        import os

        cache_roots: list[Path] = []
        seen: set[Path] = set()

        def _add(path: Path) -> None:
            resolved = path.expanduser()
            key = resolved.resolve() if resolved.exists() else resolved
            if key in seen:
                return
            seen.add(key)
            cache_roots.append(resolved)

        hub_cache = os.environ.get("HF_HUB_CACHE")
        hf_home = os.environ.get("HF_HOME")
        if hub_cache:
            _add(Path(hub_cache))
        if hf_home:
            _add(Path(hf_home) / "hub")
        # Honor HF override isolation: do not fall through to the user default
        # cache when tests / operators pin HF_HUB_CACHE or HF_HOME.
        if not hub_cache and not hf_home:
            # Common external-SSD layout: PANTRY_DATA=$SSD/huggingface/pantry
            # with the shared hub at $SSD/huggingface/hub (sibling, not nested).
            # Prioritize external storage so downloads land on the external volume.
            if self.data_root.name == "pantry":
                sibling = self.data_root.parent / "hub"
                _add(sibling)
            if self.data_root != self.root:
                _add(self.data_root / "huggingface" / "hub")
            _add(Path.home() / ".cache" / "huggingface" / "hub")
        elif self.data_root != self.root and self.data_root.name == "pantry":
            # Even with HF_* set, also see the sibling hub next to PANTRY_DATA.
            _add(self.data_root.parent / "hub")

        return cache_roots

    def primary_hf_cache_dir(self) -> Path:
        """Return the primary directory where new Hugging Face downloads should be stored."""
        import os

        hub_cache = os.environ.get("HF_HUB_CACHE")
        if hub_cache:
            return Path(hub_cache).expanduser()
        hf_home = os.environ.get("HF_HOME")
        if hf_home:
            return (Path(hf_home) / "hub").expanduser()

        if self.data_root.name == "pantry":
            return (self.data_root.parent / "hub").expanduser()
        if self.data_root != self.root:
            return (self.data_root / "huggingface" / "hub").expanduser()

        return (Path.home() / ".cache" / "huggingface" / "hub").expanduser()

    def hf_repo_cache_dirs(self, repo_id: str) -> list[Path]:
        """Return unique Hugging Face cache dirs for a repo_id in search order.

        See ``find_hf_snapshot()`` for details.
        """
        if not re.fullmatch(r"[^/\s]+/[^/\s]+", repo_id):
            return []

        folder_name = f"models--{repo_id.replace('/', '--')}"
        return [root / folder_name for root in self.hf_cache_roots()]
        
        # out: list[Path] = []
        # for root in self.hf_cache_roots():
        #     snapshots_dir = root / folder_name / "snapshots"
        #     if snapshots_dir.is_dir():
        #         out.append(snapshots_dir)
        # return out

    def find_hf_snapshot(self, repo_id: str, revision: str | None = None) -> Path | None:
        """Locate a snapshot for repo_id in the shared Hugging Face cache.

        Search order (unique roots, first hit wins):
        1. ``HF_HUB_CACHE`` (when set — exclusive of the default ``~/.cache`` path)
        2. ``HF_HOME/hub`` (when set)
        3. ``~/.cache/huggingface/hub`` (only when neither HF env override is set)
        4. Sibling ``…/huggingface/hub`` when ``PANTRY_DATA`` is ``…/huggingface/pantry``
        5. ``PANTRY_DATA/huggingface/hub`` when data root differs from metadata home
        """

        folder_name = f"models--{repo_id.replace('/', '--')}"
        for root in self.hf_cache_roots():
            snapshots_dir = root / folder_name / "snapshots"
            if not snapshots_dir.is_dir():
                continue

            if revision:
                cand = snapshots_dir / revision
                if cand.is_dir():
                    return cand

            # Find the most recently modified snapshot
            snaps = [s for s in snapshots_dir.iterdir() if s.is_dir()]
            if snaps:
                snaps.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return snaps[0]

        # import os

        # cache_roots: list[Path] = []
        # seen: set[Path] = set()

        # def _add(path: Path) -> None:
        #     resolved = path.expanduser()
        #     key = resolved.resolve() if resolved.exists() else resolved
        #     if key in seen:
        #         return
        #     seen.add(key)
        #     cache_roots.append(resolved)

        # hub_cache = os.environ.get("HF_HUB_CACHE")
        # hf_home = os.environ.get("HF_HOME")
        # if hub_cache:
        #     _add(Path(hub_cache))
        # if hf_home:
        #     _add(Path(hf_home) / "hub")
        # # Honor HF override isolation: do not fall through to the user default
        # # cache when tests / operators pin HF_HUB_CACHE or HF_HOME.
        # if not hub_cache and not hf_home:
        #     _add(Path.home() / ".cache" / "huggingface" / "hub")
        #     # Common external-SSD layout: PANTRY_DATA=$SSD/huggingface/pantry
        #     # with the shared hub at $SSD/huggingface/hub (sibling, not nested).
        #     if self.data_root.name == "pantry":
        #         sibling = self.data_root.parent / "hub"
        #         _add(sibling)
        #     if self.data_root != self.root:
        #         _add(self.data_root / "huggingface" / "hub")
        # elif self.data_root != self.root and self.data_root.name == "pantry":
        #     # Even with HF_* set, also see the sibling hub next to PANTRY_DATA.
        #     _add(self.data_root.parent / "hub")

        # folder_name = f"models--{repo_id.replace('/', '--')}"
        # for root in cache_roots:
        #     snapshots_dir = root / folder_name / "snapshots"
        #     if not snapshots_dir.is_dir():
        #         continue

        #     if revision:
        #         cand = snapshots_dir / revision
        #         if cand.is_dir():
        #             return cand

        #     # Find the most recently modified snapshot
        #     snaps = [s for s in snapshots_dir.iterdir() if s.is_dir()]
        #     if snaps:
        #         snaps.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        #         return snaps[0]

        # return None

    def check_dynamic_data_root(self) -> None:
        """Dynamically refresh data_root if an external drive was mounted or dismounted."""
        if getattr(self, "_explicit_data_root", False):
            return
        import os

        if not os.environ.get("PANTRY_DATA") and not os.environ.get("PANTRY_BLOBS"):
            from pantry.config import default_data

            current_default = default_data(self.root)
            if current_default != self.data_root:
                self.data_root = current_default
                self.blobs = self.data_root / "blobs"

    def _is_dir_weights_complete(self, path: Path, manifest: PackageManifest) -> bool:
        if path.is_file():
            return path.suffix.lower() in {".gguf", ".safetensors", ".bin"}
        if not path.is_dir():
            return False
        primary = (manifest.runtime.primary or "echo").lower()
        if primary == "echo" or primary.startswith("echo_"):
            return True

        # Special check for LTX-Video: supports either standard diffusers tree or single .safetensors checkpoint
        if (manifest.family or "").lower() == "ltx-video" or primary in {"ltx_video", "ltx", "ltx-video", "ltx_video_q4", "ltx_video_av", "ltx-video-q4", "ltx-video-av"}:
            if (path / "model_index.json").is_file() and (path / "transformer").is_dir():
                return True
            st_files = [f for f in path.glob("*.safetensors") if f.stat().st_size > 100 * 1024 * 1024]
            if st_files:
                return True

        # Single GGUF checkpoint in directory
        if any(path.glob("*.gguf")):
            return True

        # Root / nested config (mlx-lm, diffusers, classic HF).
        has_config = (
            (path / "config.json").is_file()
            or (path / "model_index.json").is_file()
            or (path / "transformer" / "config.json").is_file()
            or (path / "unet" / "config.json").is_file()
        )
        # Flat weight shards at repo root.
        has_root_weights = (
            any(path.glob("*.safetensors"))
            or any(path.glob("*.npz"))
            or any(path.glob("*.bin"))
            or any(path.glob("*.gguf"))
        )
        # Multi-component trees (mflux Z-Image / FLUX / LTX-Video): shards live under
        # transformer/ / text_encoder/ / vae/ and often have no root config.json.
        component_dirs = ("transformer", "unet", "text_encoder", "vae")

        # Verify any index.json files actually have their referenced shards present
        for name in component_dirs:
            cdir = path / name
            if not cdir.is_dir():
                continue
            for idx_name in ("model.safetensors.index.json", "diffusion_pytorch_model.safetensors.index.json"):
                idx_file = cdir / idx_name
                if idx_file.is_file():
                    try:
                        import json
                        with open(idx_file, "r", encoding="utf-8") as f:
                            idx_data = json.load(f)
                        weight_map = idx_data.get("weight_map", {})
                        if weight_map:
                            needed_shards = set(weight_map.values())
                            if any(not (cdir / s).is_file() for s in needed_shards):
                                return False
                    except Exception:
                        pass

        has_component_weights = any(
            (path / name).is_dir()
            and (
                any((path / name).glob("*.safetensors"))
                or any((path / name).glob("*.npz"))
                or any((path / name).glob("*.bin"))
                or (path / name / "model.safetensors.index.json").is_file()
            )
            for name in component_dirs
        )
        if has_component_weights and ((path / "transformer").is_dir() or (path / "unet").is_dir()):
            return True
        return has_config and (has_root_weights or has_component_weights)

    def resolve_weights_path(self, manifest: PackageManifest) -> Path | None:
        self.check_dynamic_data_root()
        primary = (manifest.runtime.primary or "echo").lower()
        if primary == "echo" or primary.startswith("echo_"):
            return None

        # 0. Check explicit local_path (e.g. from pantry adopt)
        if getattr(manifest.runtime, "local_path", None):
            lp = Path(manifest.runtime.local_path)
            if lp.exists() and self._is_dir_weights_complete(lp, manifest):
                return lp

        # 1. Prefer shared Hugging Face cache snapshot with complete pipeline structure
        if manifest.runtime.hf_repo:
            snap = self.find_hf_snapshot(manifest.runtime.hf_repo, manifest.runtime.hf_revision)
            if snap and self._is_dir_weights_complete(snap, manifest):
                return snap

        # 2. Check local package store
        local = self.weights_dir(manifest.id)
        if self._is_dir_weights_complete(local, manifest):
            return local

        # 3. Check if CAS recipe exists and can be materialized into local weights
        recipe = self.load_recipe(manifest.id)
        if recipe is not None:
            all_chunks = all(
                self.cas.has_chunk(ch.sha256)
                for f in recipe.files
                for ch in f.chunks
            )
            if all_chunks:
                try:
                    return self.materialize_package(manifest.id, dest_dir=local)
                except Exception:
                    pass

        return None

    def weights_ready(self, manifest: PackageManifest) -> bool:
        self.check_dynamic_data_root()
        primary = (manifest.runtime.primary or "echo").lower()
        if primary == "echo" or primary.startswith("echo_"):
            return True

        if getattr(manifest.runtime, "local_path", None):
            lp = Path(manifest.runtime.local_path)
            if lp.exists() and self._is_dir_weights_complete(lp, manifest):
                return True

        if manifest.runtime.hf_repo:
            snap = self.find_hf_snapshot(manifest.runtime.hf_repo, manifest.runtime.hf_revision)
            if snap and self._is_dir_weights_complete(snap, manifest):
                return True

        local = self.weights_dir(manifest.id)
        if self._is_dir_weights_complete(local, manifest):
            return True

        recipe = self.load_recipe(manifest.id)
        if recipe is not None:
            all_chunks = all(
                self.cas.has_chunk(ch.sha256)
                for f in recipe.files
                for ch in f.chunks
            )
            if all_chunks:
                return True

        return False

    def install_from_bundled_catalog(self, package_id: str) -> PackageManifest | None:
        from pantry.config import bundled_catalog_dir

        for mpath in bundled_catalog_dir().glob("*/manifest.json"):
            candidate = PackageManifest.model_validate_json(mpath.read_text(encoding="utf-8"))
            if candidate.id == package_id or package_id in candidate.aliases:
                return self.install_manifest_file(mpath)
        return None

    def copy_tree(self, dest: Path) -> None:
        """Test helper."""
        if self.root.exists():
            shutil.copytree(self.root, dest, dirs_exist_ok=True)
