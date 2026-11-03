from __future__ import annotations

import asyncio
import gc
import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from typing import Any

logger = logging.getLogger("pantry.runtime")

from pantry.limits import clamp_max_tokens
from pantry.schemas import ChatMessage, PackageManifest, QualityTier
from pantry.store import PackageStore
from pantry.template import apply_chat_template, strip_stop_tokens


class Runtime(ABC):
    @abstractmethod
    async def complete(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 2048,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | str | None = None,
        adapters: list[str] | None = None,
        stop: list[str] | str | None = None,
        **kwargs: Any,
    ) -> str:
        raise NotImplementedError

    async def stream(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 2048,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | str | None = None,
        adapters: list[str] | None = None,
        stop: list[str] | str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        text = await self.complete(
            manifest,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            prefer_speculative=prefer_speculative,
            draft_model=draft_model,
            num_draft_tokens=num_draft_tokens,
            prefer_prefix_cache=prefer_prefix_cache,
            prefill_step_size=prefill_step_size,
            usage=usage,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            adapters=adapters,
        )
        step = max(8, len(text) // 8 or 1)
        for i in range(0, len(text), step):
            yield text[i : i + step]
            await asyncio.sleep(0)

    async def complete_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        parts: list[str] = []
        async for chunk in self.stream_text(
            manifest,
            prompt,
            suffix=suffix,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            usage=usage,
            **kwargs,
        ):
            parts.append(chunk)
        return "".join(parts)

    async def stream_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        full = prompt if not suffix else f"{prompt}\n{suffix}"
        async for chunk in self.stream(
            manifest,
            [ChatMessage(role="user", content=full)],
            max_tokens=max_tokens,
            temperature=temperature,
            usage=usage,
            **kwargs,
        ):
            yield chunk


class EchoRuntime(Runtime):
    """Deterministic demo backend — proves template ownership + HTTP without MLX."""

    async def complete(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 2048,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | str | None = None,
        adapters: list[str] | None = None,
        stop: list[str] | str | None = None,
        **kwargs: Any,
    ) -> str:
        prompt = apply_chat_template(manifest, messages, tools=tools)
        last_user = ""
        for m in reversed(messages):
            if m.role == "user":
                last_user = m.text().strip()
                break
        draft = ""
        draft_id = None
        if prefer_speculative or draft_model:
            draft_id = draft_model or manifest.runtime.draft_package_id
            if not draft_id and (manifest.family or "") == "demo":
                draft_id = "vdplabs.demo-chat.compact.v1"
            if draft_id:
                draft = f"\n[speculative draft={draft_id}]"

        adapters_list = adapters or []
        adapter_note = ""
        if adapters_list:
            from pantry.lora import LoRAAdapterManager

            lora_mgr = LoRAAdapterManager.get()
            for ad_id in adapters_list:
                lora_mgr.apply_adapter(manifest.id, ad_id)
            adapter_note = f"\n[active lora: {', '.join(adapters_list)}]"

        cached_tokens = 0
        if prefer_prefix_cache:
            from pantry.prefix_cache import PrefixCacheManager

            cache_mgr = PrefixCacheManager.get()
            words = prompt.split()
            pseudo_tokens = [abs(hash(w)) % 100000 + 1 for w in words]
            if pseudo_tokens:
                _, _, cached_tokens = cache_mgr.lookup(manifest.id, pseudo_tokens)
                cache_mgr.insert(manifest.id, pseudo_tokens, "echo_cached_state", nbytes=len(pseudo_tokens) * 64)

        if response_format and isinstance(response_format, dict):
            import json
            from pantry.grammar import generate_schema_mock

            rf_type = response_format.get("type")
            if rf_type == "json_schema":
                schema = response_format.get("json_schema", {}).get("schema")
                mock = generate_schema_mock(schema)
                cleaned = json.dumps(mock, indent=2)
            else:
                cleaned = json.dumps({"status": "ok", "message": f"Echo JSON from {manifest.id}", "input": last_user})
        elif tools and any(m.role == "tool" for m in messages):
            tool_msg = next((m for m in reversed(messages) if m.role == "tool"), messages[-1])
            cleaned = f"Based on the tool output ({tool_msg.text()}), here is the final answer for: {last_user or 'your request'}."
        elif tools and tool_choice != "none" and (
            tool_choice in ("required", "auto")
            or isinstance(tool_choice, dict)
            or any("tool" in m.text().lower() or "weather" in m.text().lower() or "calc" in m.text().lower() for m in messages if m.role == "user")
            or True  # Default to executing tool call when tools are provided in echo mode
        ):
            import json
            from pantry.grammar import generate_schema_mock

            selected_tool = tools[0]
            if isinstance(tool_choice, dict):
                t_name = tool_choice.get("function", {}).get("name")
                for t in tools:
                    fn = t.get("function", t) if isinstance(t, dict) else {}
                    if fn.get("name") == t_name:
                        selected_tool = t
                        break
            fn_info = selected_tool.get("function", selected_tool) if isinstance(selected_tool, dict) else {}
            fn_name = fn_info.get("name", "tool_call")
            params = fn_info.get("parameters", {})
            args_mock = generate_schema_mock(params)
            cleaned = f"<tool_call>{json.dumps({'name': fn_name, 'arguments': args_mock})}</tool_call>"
        else:
            cache_note = f"\n[prefix cache: {cached_tokens} tokens reused]" if cached_tokens > 0 else ""
            img_count = sum(len(m.images()) for m in messages)
            vision_note = f"\n[vision: {img_count} image(s) processed]" if img_count > 0 else ""
            body = (
                f"[pantry echo · {manifest.id} · template={manifest.template_family}]\n"
                f"You said: {last_user or '(empty)'}\n"
                f"Prompt chars: {len(prompt)}{draft}{cache_note}{vision_note}{adapter_note}"
            )
            max_toks = clamp_max_tokens(max_tokens, manifest=manifest)
            body = body[: max_toks * 4]
            cleaned = strip_stop_tokens(body, manifest)
        if usage is not None:
            p_toks = max(1, len(prompt.split()))
            c_toks = max(1, len(cleaned.split()))
            usage["prompt_tokens"] = p_toks
            usage["completion_tokens"] = c_toks
            usage["total_tokens"] = p_toks + c_toks
            usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
            if adapters_list:
                usage["active_adapters"] = adapters_list
            if draft_id:
                k = int(num_draft_tokens or 2)
                acc = int(c_toks * 0.75)
                usage["speculative"] = {
                    "enabled": True,
                    "draft_model": draft_id,
                    "draft_package_id": draft_id,
                    "num_draft_tokens": k,
                    "draft_tokens": c_toks * k,
                    "accepted_tokens": acc,
                    "acceptance_rate": 0.75,
                    "speedup_factor": 1.45,
                }
        return cleaned

    async def complete_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        if suffix:
            body = f"    # completed code between prefix and suffix\n    return process({prompt.strip()[-10:] if prompt else 'None'})"
        else:
            body = f" [completed text from {manifest.id}: {prompt[-30:].strip() if prompt else 'empty'}]"

        cleaned = strip_stop_tokens(body, manifest, extra_stops=stop)
        if usage is not None:
            p_toks = max(1, len(prompt.split()) + (len(suffix.split()) if suffix else 0))
            c_toks = max(1, len(cleaned.split()))
            usage["prompt_tokens"] = p_toks
            usage["completion_tokens"] = c_toks
            usage["total_tokens"] = p_toks + c_toks
        return cleaned

    async def stream_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        text = await self.complete_text(
            manifest,
            prompt,
            suffix=suffix,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            usage=usage,
            **kwargs,
        )
        step = max(4, len(text) // 6 or 1)
        for i in range(0, len(text), step):
            yield text[i : i + step]
            await asyncio.sleep(0)


def resolve_draft_path(
    store: PackageStore | None,
    manifest: PackageManifest,
    *,
    prefer_speculative: bool,
    draft_model: str | None = None,
) -> tuple[str | None, str | None]:
    """Return (draft_weights_path, draft_package_id) when speculative can run."""
    if not prefer_speculative and not draft_model:
        return None, None
    if store is None:
        return None, None

    draft_man: PackageManifest | None = None

    # 1. Explicit draft model requested
    if draft_model:
        from pantry.resolve import find_by_model_string

        draft_man = store.load_manifest(draft_model)
        if draft_man is None:
            draft_man = find_by_model_string(
                draft_model, store.list_manifests(), is_ready=store.weights_ready
            )

    # 2. Manifest curated draft_package_id
    if draft_man is None and manifest.runtime.draft_package_id:
        draft_man = store.load_manifest(manifest.runtime.draft_package_id)

    # 3. Dynamic discovery if prefer_speculative is set and weights are ready
    if draft_man is None and prefer_speculative:
        fam = (manifest.family or "").lower()
        candidates = [
            p
            for p in store.list_manifests()
            if p.id != manifest.id
            and "text" in p.modalities
            and (p.family or "").lower() == fam
            and (p.ram_gb_min or 0) < (manifest.ram_gb_min or 0)
            and store.weights_ready(p)
        ]
        if candidates:
            candidates.sort(
                key=lambda p: (
                    0 if p.quality_tier == QualityTier.compact else 1,
                    p.ram_gb_min,
                )
            )
            draft_man = candidates[0]

    if draft_man is None or not store.weights_ready(draft_man):
        return None, None

    resolved = store.resolve_weights_path(draft_man)
    if resolved is not None:
        return str(resolved), draft_man.id
    return str(store.weights_dir(draft_man.id)), draft_man.id


def warmup_mlx_model(model: Any) -> None:
    """Pre-page model weights into unified memory chunk-by-chunk to prevent Metal GPU watchdog timeouts.

    When weights are stored on external SSDs or large models (>15 GB) are loaded,
    paging all weights into unified memory during a single forward pass can exceed the macOS Metal
    GPU watchdog timer (5-10s), causing kIOGPUCommandBufferCallbackErrorTimeout.
    Evaluating layer-by-layer keeps each command buffer execution fast (<0.5s) and safe.
    """
    try:
        import mlx.core as mx

        layers = []
        if hasattr(model, "layers"):
            layers = model.layers
        elif hasattr(model, "model") and hasattr(model.model, "layers"):
            layers = model.model.layers
        elif hasattr(model, "language_model") and hasattr(model.language_model, "model"):
            layers = getattr(model.language_model.model, "layers", [])

        for layer in layers:
            mx.eval(layer.parameters())
        mx.eval(model.parameters())
    except Exception as e:
        logger.debug("Layer warmup skipped or encountered error: %s", e)


def load_mlx_model(
    path_or_hf_repo: str,
    tokenizer_config: dict[str, Any] | None = None,
    model_config: dict[str, Any] | None = None,
    adapter_path: str | None = None,
    lazy: bool = True,
    warmup: bool = True,
) -> tuple[Any, Any]:
    """Load model and tokenizer using mlx-lm, supporting strict=False fallback for FP8/MoE weights."""
    import pathlib

    try:
        from mlx_lm.utils import _download, load_adapters, load_model, load_tokenizer
    except ImportError as e:
        raise RuntimeError(
            "MLX runtime requested but mlx-lm is not installed. "
            "pip install 'pantry[mlx]' then retry."
        ) from e

    p = pathlib.Path(path_or_hf_repo)
    model_path = p if p.exists() else _download(path_or_hf_repo)

    tok_cfg = {"trust_remote_code": True}
    if tokenizer_config:
        tok_cfg.update(tokenizer_config)

    try:
        model, config = load_model(model_path, lazy=lazy, strict=False, model_config=model_config)
    except Exception:
        model, config = load_model(model_path, lazy=lazy, strict=True, model_config=model_config)

    if adapter_path is not None:
        model = load_adapters(model, adapter_path)
        model.eval()

    if warmup:
        warmup_mlx_model(model)

    tokenizer = load_tokenizer(
        model_path, tok_cfg, eos_token_ids=config.get("eos_token_id", None)
    )
    return model, tokenizer


class MLXRuntime(Runtime):
    """Optional mlx-lm backend. Import is deferred so pantry works without [mlx]."""

    def __init__(self, store: PackageStore | None = None) -> None:
        self.store = store
        self._models: dict[str, tuple[object, object]] = {}

    def unload(self, package_id: str | None = None) -> None:
        if package_id is None:
            self._models.clear()
        elif self.store is not None:
            path = str(self.store.weights_dir(package_id))
            self._models.pop(path, None)
            man = self.store.load_manifest(package_id)
            if man:
                resolved = self.store.resolve_weights_path(man)
                if resolved:
                    self._models.pop(str(resolved), None)
                if man.runtime and man.runtime.draft_package_id:
                    draft_id = man.runtime.draft_package_id
                    draft_path = str(self.store.weights_dir(draft_id))
                    self._models.pop(draft_path, None)
                    draft_man = self.store.load_manifest(draft_id)
                    if draft_man:
                        d_resolved = self.store.resolve_weights_path(draft_man)
                        if d_resolved:
                            self._models.pop(str(d_resolved), None)
                    self.store.mark_unloaded(draft_id)
            self.store.mark_unloaded(package_id)
        gc.collect()
        try:
            import mlx.core as mx  # type: ignore

            mx.clear_cache()
        except Exception:  # noqa: BLE001, S110 — best-effort reclaim
            pass

    async def complete(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 512,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | str | None = None,
        adapters: list[str] | None = None,
        stop: list[str] | str | None = None,
        **kwargs: Any,
    ) -> str:
        parts: list[str] = []
        async for chunk in self.stream(
            manifest,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            prefer_speculative=prefer_speculative,
            draft_model=draft_model,
            num_draft_tokens=num_draft_tokens,
            prefer_prefix_cache=prefer_prefix_cache,
            prefill_step_size=prefill_step_size,
            usage=usage,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            adapters=adapters,
            stop=stop,
            **kwargs,
        ):
            parts.append(chunk)
        raw = strip_stop_tokens("".join(parts), manifest)
        if response_format:
            from pantry.grammar import StrictToolCallGuard

            return StrictToolCallGuard.enforce_response_format(raw, response_format)
        return raw

    async def stream(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 512,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | str | None = None,
        adapters: list[str] | None = None,
        stop: list[str] | str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        try:
            from mlx_lm import stream_generate  # type: ignore
        except ImportError as e:
            raise RuntimeError(
                "MLX runtime requested but mlx-lm is not installed. "
                "pip install 'pantry[mlx]' then retry."
            ) from e

        model_path = self._resolve_weights_path(manifest)
        if model_path not in self._models:
            loaded = await asyncio.to_thread(load_mlx_model, model_path)
            self._models[model_path] = loaded  # type: ignore[assignment]
        if self.store is not None:
            self.store.mark_loaded(manifest.id, pin=False)
        model, tokenizer = self._models[model_path]

        if adapters:
            from pantry.lora import LoRAAdapterManager

            lora_mgr = LoRAAdapterManager.get()
            for ad_id in adapters:
                lora_mgr.apply_adapter(manifest.id, ad_id, model_instance=model)

        draft_path, draft_id = resolve_draft_path(
            self.store,
            manifest,
            prefer_speculative=prefer_speculative,
            draft_model=draft_model,
        )
        draft_model_obj = None
        if draft_path is not None:
            if draft_path not in self._models:
                loaded_draft = await asyncio.to_thread(load_mlx_model, draft_path)
                self._models[draft_path] = loaded_draft  # type: ignore[assignment]
            draft_model_obj, _draft_tok = self._models[draft_path]

        prompt = None
        if hasattr(tokenizer, "apply_chat_template"):
            try:
                hf_msgs = []
                for m in messages:
                    msg_dict: dict[str, Any] = {"role": m.role, "content": m.text()}
                    if m.tool_calls:
                        msg_dict["tool_calls"] = m.tool_calls
                    if m.tool_call_id:
                        msg_dict["tool_call_id"] = m.tool_call_id
                    if m.name:
                        msg_dict["name"] = m.name
                    hf_msgs.append(msg_dict)
                prompt = tokenizer.apply_chat_template(
                    hf_msgs,
                    tools=tools,
                    tokenize=False,
                    add_generation_prompt=True,
                )
            except Exception:
                prompt = None

        if not prompt:
            prompt = apply_chat_template(manifest, messages, tools=tools)

        max_toks = clamp_max_tokens(max_tokens, manifest=manifest)
        temp = 0.0 if temperature is None else float(temperature)

        prompt_tokens: list[int] = []
        try:
            prompt_tokens = list(tokenizer.encode(prompt))
        except Exception:  # noqa: BLE001
            prompt_tokens = [abs(hash(w)) % 100000 + 1 for w in prompt.split()]

        # Enforce context limits so massive prompts do not exceed KV cache bounds or trigger Metal GPU watchdog timeouts
        context_limit = getattr(manifest, "context_max", None) or 131072
        max_prompt_len = max(512, context_limit - max_toks)
        if len(prompt_tokens) > max_prompt_len:
            logger.warning(
                "Prompt length (%d tokens) exceeds model context headroom (%d tokens of %d limit). "
                "Truncating prompt to fit within model context window.",
                len(prompt_tokens),
                max_prompt_len,
                context_limit,
            )
            prompt_tokens = prompt_tokens[-max_prompt_len:]

        prompt_tokens_count = len(prompt_tokens)

        from pantry.prefix_cache import PrefixCacheManager

        cache_mgr = PrefixCacheManager.get()
        cached_tokens_count = 0
        cached_kv_state = None
        gen_prompt: Any = prompt_tokens if prompt_tokens else prompt

        if prefer_prefix_cache and prompt_tokens:
            cached_kv_state, remaining_tokens, cached_tokens_count = cache_mgr.lookup(
                model_path, prompt_tokens
            )
            if cached_kv_state is not None:
                gen_prompt = remaining_tokens

        if usage is not None:
            usage["prompt_tokens"] = prompt_tokens_count
            usage["completion_tokens"] = 0
            usage["total_tokens"] = prompt_tokens_count
            usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens_count}

        queue: asyncio.Queue[str | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        errors: list[BaseException] = []
        cancel = threading.Event()
        gen_tokens_count = [0]
        accepted_tokens_count = [0]
        generated_token_ids: list[int] = []
        active_cache = cached_kv_state

        def _produce() -> None:
            nonlocal active_cache
            try:
                from mlx_lm.models.cache import make_prompt_cache
                from mlx_lm.sample_utils import (  # type: ignore
                    make_logits_processors,
                    make_sampler,
                )

                if active_cache is None:
                    active_cache = make_prompt_cache(model)

                sampler = make_sampler(temp=temp)
                # Small instruct / R1-distill models often skip EOS and restate CoT;
                # stronger penalty on reasoning packs + StreamStopper cuts the rest.
                role = (manifest.role or "").lower()
                family = (manifest.family or "").lower()
                is_reasoning = role == "reasoning" or "deepseek-r1" in family or "r1" in family
                processors = make_logits_processors(
                    repetition_penalty=1.25 if is_reasoning else 1.15,
                    repetition_context_size=128 if is_reasoning else 64,
                    frequency_penalty=0.35 if is_reasoning else 0.2,
                )
                if response_format:
                    try:
                        from pantry.grammar import JsonLogitsProcessor

                        processors.append(JsonLogitsProcessor(tokenizer))
                    except Exception as e:
                        logger.warning("Could not attach JsonLogitsProcessor: %s", e)
                kwargs: dict = {
                    "max_tokens": max_toks,
                    "sampler": sampler,
                    "logits_processors": processors,
                    "prompt_cache": active_cache,
                    "prefill_step_size": prefill_step_size,
                }
                if draft_model_obj is not None:
                    kwargs["draft_model"] = draft_model_obj
                    if num_draft_tokens is not None:
                        kwargs["num_draft_tokens"] = int(num_draft_tokens)
                gen = stream_generate(model, tokenizer, prompt=gen_prompt, **kwargs)
                for item in gen:
                    if cancel.is_set():
                        break
                    gt = getattr(item, "generation_tokens", None)
                    if gt is not None:
                        gen_tokens_count[0] = int(gt)
                    else:
                        gen_tokens_count[0] += 1
                    if getattr(item, "from_draft", False):
                        accepted_tokens_count[0] += 1
                    tok = getattr(item, "token", None)
                    if tok is not None:
                        generated_token_ids.append(int(tok))
                    text = getattr(item, "text", None) or ""
                    if text:
                        loop.call_soon_threadsafe(queue.put_nowait, text)
            except BaseException as exc:  # noqa: BLE001 — surface to async consumer
                errors.append(exc)
            finally:
                if (
                    prefer_prefix_cache
                    and active_cache is not None
                    and not cancel.is_set()
                    and prompt_tokens
                ):
                    try:
                        full_tokens = prompt_tokens + generated_token_ids
                        cache_mgr.insert(model_path, full_tokens, active_cache)
                    except Exception as e:
                        logger.warning("Failed to index prefix cache: %s", e)
                loop.call_soon_threadsafe(queue.put_nowait, None)

        from pantry.stop import StreamStopper

        extra_stops = kwargs.get("stop") or kwargs.get("extra_stops")
        if isinstance(extra_stops, str):
            extra_stops = [extra_stops]
        stopper = StreamStopper(manifest, extra_stops=extra_stops)
        producer = asyncio.create_task(asyncio.to_thread(_produce))
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                piece = stopper.push(chunk)
                if piece:
                    yield piece
                if stopper.halted:
                    cancel.set()
                    break
            if errors:
                raise RuntimeError(f"mlx generation failed: {errors[0]}") from errors[0]
        finally:
            cancel.set()
            await producer
            if usage is not None:
                total_gen = gen_tokens_count[0]
                usage["prompt_tokens"] = prompt_tokens_count
                usage["completion_tokens"] = total_gen
                usage["total_tokens"] = prompt_tokens_count + total_gen
                if draft_model_obj is not None and draft_id is not None:
                    acc = accepted_tokens_count[0]
                    k = int(num_draft_tokens or 2)
                    verify_steps = max(1, total_gen - acc)
                    drafted = verify_steps * k
                    acc_rate = round(acc / max(1, drafted), 3)
                    speedup = round(
                        (acc + verify_steps) / max(1, verify_steps * (1 + k * 0.2)),
                        2,
                    )
                    usage["speculative"] = {
                        "enabled": True,
                        "draft_model": draft_id,
                        "draft_package_id": draft_id,
                        "num_draft_tokens": k,
                        "draft_tokens": drafted,
                        "accepted_tokens": acc,
                        "acceptance_rate": min(1.0, acc_rate),
                        "speedup_factor": max(1.0, speedup),
                    }

    async def complete_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        parts: list[str] = []
        async for chunk in self.stream_text(
            manifest,
            prompt,
            suffix=suffix,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            usage=usage,
            **kwargs,
        ):
            parts.append(chunk)
        return "".join(parts)

    async def stream_text(
        self,
        manifest: PackageManifest,
        prompt: str,
        suffix: str | None = None,
        *,
        max_tokens: int | None = 128,
        temperature: float | None = None,
        stop: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        try:
            from mlx_lm import stream_generate
        except ImportError as e:
            raise RuntimeError("MLX runtime requested but mlx-lm is not installed.") from e

        model_path = self._resolve_weights_path(manifest)
        if model_path not in self._models:
            loaded = await asyncio.to_thread(load_mlx_model, model_path)
            self._models[model_path] = loaded
        if self.store is not None:
            self.store.mark_loaded(manifest.id, pin=False)
        model, tokenizer = self._models[model_path]

        fam = (manifest.family or "").lower()
        if suffix:
            if "deepseek" in fam or "starcoder" in fam:
                full_prompt = f"<｜fim begin｜>{prompt}<｜fim hole｜>{suffix}<｜fim end｜>"
            elif "llama" in fam or "codellama" in fam:
                full_prompt = f"<PRE> {prompt} <SUF>{suffix} <MID>"
            else:
                full_prompt = f"<|fim_prefix|>{prompt}<|fim_suffix|>{suffix}<|fim_middle|>"
        else:
            full_prompt = prompt

        max_toks = clamp_max_tokens(max_tokens, manifest=manifest)
        temp = 0.0 if temperature is None else float(temperature)

        prompt_tokens: list[int] = []
        try:
            prompt_tokens = list(tokenizer.encode(full_prompt))
        except Exception:
            prompt_tokens = [abs(hash(w)) % 100000 + 1 for w in full_prompt.split()]

        context_limit = getattr(manifest, "context_max", None) or 131072
        max_prompt_len = max(512, context_limit - max_toks)
        if len(prompt_tokens) > max_prompt_len:
            logger.warning(
                "Raw prompt length (%d tokens) exceeds model context headroom (%d tokens of %d limit). "
                "Truncating prompt to fit within model context window.",
                len(prompt_tokens),
                max_prompt_len,
                context_limit,
            )
            prompt_tokens = prompt_tokens[-max_prompt_len:]

        prompt_tokens_count = len(prompt_tokens)

        if usage is not None:
            usage["prompt_tokens"] = prompt_tokens_count
            usage["completion_tokens"] = 0
            usage["total_tokens"] = prompt_tokens_count

        queue: asyncio.Queue[str | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        errors: list[BaseException] = []
        cancel = threading.Event()
        gen_tokens_count = [0]

        def _produce() -> None:
            try:
                from mlx_lm.models.cache import make_prompt_cache
                from mlx_lm.sample_utils import make_logits_processors, make_sampler

                prompt_cache = make_prompt_cache(model)
                sampler = make_sampler(temp=temp)
                processors = make_logits_processors(repetition_penalty=1.05)
                gen = stream_generate(
                    model,
                    tokenizer,
                    prompt=prompt_tokens if prompt_tokens else full_prompt,
                    max_tokens=max_toks,
                    sampler=sampler,
                    logits_processors=processors,
                    prompt_cache=prompt_cache,
                    prefill_step_size=512,
                )
                for item in gen:
                    if cancel.is_set():
                        break
                    gt = getattr(item, "generation_tokens", None)
                    if gt is not None:
                        gen_tokens_count[0] = int(gt)
                    else:
                        gen_tokens_count[0] += 1
                    text = getattr(item, "text", None) or ""
                    if text:
                        loop.call_soon_threadsafe(queue.put_nowait, text)
            except BaseException as exc:
                errors.append(exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        from pantry.stop import StreamStopper

        extra_stops = stop or []
        stopper = StreamStopper(manifest, extra_stops=extra_stops)
        producer = asyncio.create_task(asyncio.to_thread(_produce))
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                piece = stopper.push(chunk)
                if piece:
                    yield piece
                if stopper.halted:
                    cancel.set()
                    break
            if errors:
                raise RuntimeError(f"mlx text generation failed: {errors[0]}") from errors[0]
        finally:
            cancel.set()
            await producer
            if usage is not None:
                usage["completion_tokens"] = gen_tokens_count[0]
                usage["total_tokens"] = prompt_tokens_count + gen_tokens_count[0]

    def _resolve_weights_path(self, manifest: PackageManifest) -> str:
        if self.store is not None:
            resolved = self.store.resolve_weights_path(manifest)
            if resolved is not None:
                return str(resolved)
            path = self.store.weights_dir(manifest.id)
            if self.store.weights_ready(manifest):
                return str(path)
            raise RuntimeError(
                f"package {manifest.id} weights not pulled — run: pantry pull {manifest.id}"
            )
        ref = manifest.runtime.mlc_artifact or manifest.runtime.hf_repo or ""
        if not ref:
            raise RuntimeError(f"package {manifest.id} has no weights path for MLX")
        return ref


class CUDARuntime(Runtime):
    """PyTorch / Hugging Face Transformers backend for NVIDIA CUDA and Linux systems."""

    def __init__(self, store: PackageStore | None = None) -> None:
        self.store = store
        self._models: dict[str, tuple[object, object]] = {}

    def unload(self, package_id: str | None = None) -> None:
        if package_id is None:
            self._models.clear()
        elif self.store is not None:
            path = str(self.store.weights_dir(package_id))
            self._models.pop(path, None)
            man = self.store.load_manifest(package_id)
            if man:
                resolved = self.store.resolve_weights_path(man)
                if resolved:
                    self._models.pop(str(resolved), None)
            self.store.mark_unloaded(package_id)
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _resolve_model_path(self, manifest: PackageManifest) -> str:
        if self.store is not None:
            resolved = self.store.resolve_weights_path(manifest)
            if resolved is not None:
                return str(resolved)
            path = self.store.weights_dir(manifest.id)
            if path.is_dir() and any(path.iterdir()):
                return str(path)
        ref = manifest.runtime.hf_repo or manifest.runtime.mlc_artifact or ""
        if ref:
            return ref
        raise RuntimeError(f"package {manifest.id} has no weights path for CUDA/PyTorch")

    def _get_model(self, manifest: PackageManifest) -> tuple[object, object]:
        path_str = self._resolve_model_path(manifest)
        if path_str in self._models:
            return self._models[path_str]

        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore

        device = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.bfloat16 if (torch.cuda.is_available() and torch.cuda.is_bf16_supported()) else torch.float16

        tokenizer = AutoTokenizer.from_pretrained(path_str, trust_remote_code=True)
        model = AutoModelForCausalLM.from_pretrained(
            path_str,
            torch_dtype=dtype,
            device_map="auto" if device == "cuda" else None,
            trust_remote_code=True,
        )
        if device == "cpu":
            model = model.to("cpu")

        self._models[path_str] = (model, tokenizer)
        if self.store is not None:
            self.store.mark_loaded(manifest.id)
        return model, tokenizer

    async def complete(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 2048,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        **kwargs: Any,
    ) -> str:
        parts: list[str] = []
        async for chunk in self.stream(
            manifest,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            prefer_speculative=prefer_speculative,
            draft_model=draft_model,
            num_draft_tokens=num_draft_tokens,
            prefer_prefix_cache=prefer_prefix_cache,
            prefill_step_size=prefill_step_size,
            usage=usage,
            tools=tools,
            **kwargs,
        ):
            parts.append(chunk)
        raw = strip_stop_tokens("".join(parts), manifest)
        response_format = kwargs.get("response_format")
        if response_format:
            from pantry.grammar import StrictToolCallGuard

            return StrictToolCallGuard.enforce_response_format(raw, response_format)
        return raw

    async def stream(
        self,
        manifest: PackageManifest,
        messages: list[ChatMessage],
        *,
        max_tokens: int | None,
        temperature: float | None,
        prefer_speculative: bool = False,
        draft_model: str | None = None,
        num_draft_tokens: int | None = None,
        prefer_prefix_cache: bool = True,
        prefill_step_size: int = 2048,
        usage: dict[str, Any] | None = None,
        tools: list[dict] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        try:
            from transformers import TextIteratorStreamer  # type: ignore
        except ImportError as e:
            raise RuntimeError(f"PyTorch/Transformers not available for CUDA runtime: {e}") from e

        model, tokenizer = await asyncio.to_thread(self._get_model, manifest)
        prompt = None
        if hasattr(tokenizer, "apply_chat_template"):
            try:
                hf_msgs = []
                for m in messages:
                    msg_dict: dict[str, Any] = {"role": m.role, "content": m.text()}
                    if m.tool_calls:
                        msg_dict["tool_calls"] = m.tool_calls
                    if m.tool_call_id:
                        msg_dict["tool_call_id"] = m.tool_call_id
                    if m.name:
                        msg_dict["name"] = m.name
                    hf_msgs.append(msg_dict)
                prompt = tokenizer.apply_chat_template(
                    hf_msgs,
                    tools=tools,
                    tokenize=False,
                    add_generation_prompt=True,
                )
            except Exception:
                prompt = None

        if not prompt:
            prompt = apply_chat_template(manifest, messages, tools=tools)

        max_toks = clamp_max_tokens(max_tokens, manifest.limits.max_tokens_soft)

        inputs = tokenizer(prompt, return_tensors="pt")
        device = next(model.parameters()).device
        inputs = {k: v.to(device) for k, v in inputs.items()}
        prompt_len = inputs["input_ids"].shape[1]

        streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
        gen_kwargs = {
            **inputs,
            "streamer": streamer,
            "max_new_tokens": max_toks,
            "do_sample": (temperature or 0.7) > 0.0,
            "temperature": max(0.01, float(temperature or 0.7)),
        }

        thread = threading.Thread(target=model.generate, kwargs=gen_kwargs)
        thread.start()

        generated_chunks = []
        loop = asyncio.get_running_loop()

        def _next_chunk():
            try:
                return next(streamer)
            except StopIteration:
                return None

        while True:
            chunk = await loop.run_in_executor(None, _next_chunk)
            if chunk is None:
                break
            generated_chunks.append(chunk)
            yield chunk

        thread.join()
        if usage is not None:
            full_out = "".join(generated_chunks)
            out_toks = len(tokenizer.encode(full_out))
            usage["prompt_tokens"] = prompt_len
            usage["completion_tokens"] = out_toks
            usage["total_tokens"] = prompt_len + out_toks


class RuntimeHub:
    """Process-wide runtime instances keyed by engine."""

    def __init__(self, store: PackageStore, worker_isolation: bool = False) -> None:
        self.store = store
        self.worker_isolation = worker_isolation
        self.echo = EchoRuntime()
        if worker_isolation:
            from pantry.worker import IsolatedCUDARuntime, IsolatedMLXRuntime

            self.mlx: Runtime = IsolatedMLXRuntime(store)
            self.cuda: Runtime = IsolatedCUDARuntime(store)
        else:
            self.mlx = MLXRuntime(store)
            self.cuda = CUDARuntime(store)
        self._mflux_image: object | None = None
        self._mlx_vision: object | None = None
        self._whisper_audio: object | None = None
        self._rerank_runtime: object | None = None
        self._embed_runtime: object | None = None

    def for_manifest(self, manifest: PackageManifest) -> Runtime:
        primary = (manifest.runtime.primary or "echo").lower()
        if primary in {"mlx", "mlx_lm", "mlx-lm"}:
            try:
                import mlx.core  # type: ignore

                return self.mlx
            except Exception:
                try:
                    import torch

                    if torch.cuda.is_available():
                        return self.cuda
                except Exception:
                    pass
                return self.echo
        if primary in {"echo_vlm", "echo-vlm", "vlm-echo", "vision_echo"}:
            from pantry.vision import EchoVisionRuntime

            return EchoVisionRuntime(self.store)
        if primary in {"mlx_vlm", "mlx-vlm"}:
            return self.vision_runtime(manifest)  # type: ignore[return-value]
        if primary in {"cuda", "vllm", "transformers", "pytorch"}:
            return self.cuda
        return self.echo

    def vision_runtime(self, manifest: PackageManifest) -> object:
        """Shared MLX vision runtime so VLM models stay warm across requests."""
        from pantry.vision import vision_runtime_for

        primary = (manifest.runtime.primary or "echo_vlm").lower()
        if primary in {"mlx_vlm", "mlx-vlm"}:
            if self._mlx_vision is None:
                self._mlx_vision = vision_runtime_for(manifest, self.store)
            return self._mlx_vision
        return vision_runtime_for(manifest, self.store)

    def audio_runtime(self, manifest: PackageManifest) -> object:
        """Shared audio transcription runtime."""
        from pantry.audio_runtime import audio_transcription_runtime_for

        primary = (manifest.runtime.primary or "").lower()
        if primary in {"mlx_whisper", "mlx-whisper", "whisper", "mlx"}:
            if self._whisper_audio is None:
                self._whisper_audio = audio_transcription_runtime_for(manifest, self.store)
            return self._whisper_audio
        return audio_transcription_runtime_for(manifest, self.store)

    def rerank_runtime(self, manifest: PackageManifest) -> object:
        """Shared cross-encoder rerank runtime."""
        from pantry.rerank import rerank_runtime_for

        primary = (manifest.runtime.primary or "echo_rerank").lower()
        if primary in {"mlx", "mlx_lm", "mlx-lm", "cuda", "transformers", "pytorch"}:
            if self._rerank_runtime is None:
                self._rerank_runtime = rerank_runtime_for(manifest, self.store)
            return self._rerank_runtime
        return rerank_runtime_for(manifest, self.store)

    def embed_runtime(self, manifest: PackageManifest) -> object:
        """Shared embedding runtime."""
        from pantry.embed_runtime import embed_runtime_for

        primary = (manifest.runtime.primary or "echo_embed").lower()
        if primary in {"mlx", "mlx_lm", "mlx-lm"}:
            if self._embed_runtime is None:
                self._embed_runtime = embed_runtime_for(manifest, self.store)
            return self._embed_runtime
        return embed_runtime_for(manifest, self.store)

    def image_runtime(self, manifest: PackageManifest) -> object:
        """Shared mflux/echo image runtime so models stay warm across HTTP requests."""
        from pantry.image_runtime import image_runtime_for

        primary = (manifest.runtime.primary or "").lower()
        if primary in {"mflux", "flux", "flux1"}:
            if self._mflux_image is None:
                self._mflux_image = image_runtime_for(manifest, self.store)
            return self._mflux_image
        return image_runtime_for(manifest, self.store)

    def video_runtime(self, manifest: PackageManifest) -> object:
        """Video generation runtime."""
        from pantry.video_runtime import video_runtime_for

        return video_runtime_for(manifest, self.store)

    def music_runtime(self, manifest: PackageManifest) -> object:
        """Music generation runtime."""
        from pantry.music_runtime import music_runtime_for

        return music_runtime_for(manifest, self.store)


    def unload(self, package_id: str | None = None) -> None:
        if hasattr(self.mlx, "unload"):
            self.mlx.unload(package_id)
        if hasattr(self.cuda, "unload"):
            self.cuda.unload(package_id)
        if self._mflux_image is not None and hasattr(self._mflux_image, "unload"):
            self._mflux_image.unload(package_id)
            models = getattr(self._mflux_image, "_models", None)
            if package_id is None or not models:
                self._mflux_image = None
        if self._mlx_vision is not None and hasattr(self._mlx_vision, "unload"):
            self._mlx_vision.unload(package_id)
            models = getattr(self._mlx_vision, "_models", None)
            if package_id is None or not models:
                self._mlx_vision = None
        if self._whisper_audio is not None and hasattr(self._whisper_audio, "unload"):
            self._whisper_audio.unload(package_id)
            models = getattr(self._whisper_audio, "_models", None)
            if package_id is None or not models:
                self._whisper_audio = None
        if self._rerank_runtime is not None and hasattr(self._rerank_runtime, "unload"):
            self._rerank_runtime.unload(package_id)
            models = getattr(self._rerank_runtime, "_models", None)
            if package_id is None or not models:
                self._rerank_runtime = None
        if self._embed_runtime is not None and hasattr(self._embed_runtime, "unload"):
            self._embed_runtime.unload(package_id)
            models = getattr(self._embed_runtime, "_models", None)
            if package_id is None or not models:
                self._embed_runtime = None
        try:
            from pantry.video_runtime import _shared_ltx_video_runtime

            if _shared_ltx_video_runtime is not None and hasattr(_shared_ltx_video_runtime, "unload"):
                _shared_ltx_video_runtime.unload(package_id)
        except Exception:
            pass
        try:
            from pantry.music_runtime import _shared_mlx_music_runtime

            if _shared_mlx_music_runtime is not None and hasattr(_shared_mlx_music_runtime, "unload"):
                _shared_mlx_music_runtime.unload(package_id)
        except Exception:
            pass


def runtime_for(manifest: PackageManifest, store: PackageStore | None = None) -> Runtime:
    hub = RuntimeHub(store) if store is not None else None
    if hub is not None:
        return hub.for_manifest(manifest)
    primary = (manifest.runtime.primary or "echo").lower()
    if primary in {"echo_vlm", "echo-vlm", "vlm-echo", "vision_echo"}:
        from pantry.vision import EchoVisionRuntime

        return EchoVisionRuntime(store)
    if primary in {"mlx_vlm", "mlx-vlm"}:
        from pantry.vision import vision_runtime_for

        return vision_runtime_for(manifest, store)
    if primary in {"mlx", "mlx_lm", "mlx-lm"}:
        try:
            import mlx.core  # type: ignore

            return MLXRuntime(store)
        except Exception:
            try:
                import torch

                if torch.cuda.is_available():
                    return CUDARuntime(store)
            except Exception:
                pass
            return EchoRuntime()
    if primary in {"cuda", "vllm", "transformers", "pytorch"}:
        return CUDARuntime(store)
    return EchoRuntime()
