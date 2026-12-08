"""Optional query router: classify complexity, then pick a chat tier.

Inspired by “small model decides simple vs plan” demos (e.g. Nemotron-style
routers). Pantry maps the decision onto capability resolve soft aliases
(``chat-compact`` / ``chat-standard`` / ``chat-extreme``) so a single client
URL avoids accidental huge-model loads.

Enable with ``PANTRY_ROUTER=1``. Soft aliases ``chat-auto`` / ``auto`` always
route when the router module is used. With ``PANTRY_ROUTER=1``, soft aliases
``chat`` / ``chat-standard`` / ``default`` are also rewritten.

Pinned package ids (exact manifest ids / HF-style ids) are never rewritten.
Optional LLM refine: ``PANTRY_ROUTER_LLM=1`` (uses chat-compact when ready).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger("pantry.router")

ROUTER_ALIASES = frozenset({"chat-auto", "auto", "router"})
REWRITE_ALIASES = frozenset({"chat", "chat-standard", "default"})
COMPLEXITY_TO_ALIAS = {
    "simple": "chat-compact",
    "standard": "chat-standard",
    "complex": "chat-extreme",
}


def router_enabled() -> bool:
    return os.environ.get("PANTRY_ROUTER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def router_llm_enabled() -> bool:
    return os.environ.get("PANTRY_ROUTER_LLM", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def should_route_model(model: str) -> bool:
    key = (model or "").strip().lower()
    if key in ROUTER_ALIASES:
        return True
    if router_enabled() and key in REWRITE_ALIASES:
        return True
    return False


@dataclass
class RouteDecision:
    complexity: str  # simple | standard | complex
    alias: str  # chat-compact | chat-standard | chat-extreme
    prefer_speculative: bool
    reason: str
    method: str  # heuristic | llm | heuristic+llm
    source_model: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_PLAN_HINTS = re.compile(
    r"\b("
    r"plan|step[- ]by[- ]step|multi[- ]step|break(?:\s+it)?\s+down|"
    r"architect|design (?:a|the|an)|implement|refactor|debug|"
    r"compare and contrast|trade-?offs?|research|analyze|analyse|"
    r"write (?:a )?(?:full |complete )?(?:app|service|api|library)|"
    r"agent|tool(?:s)? call|function call|orchestrat"
    r")\b",
    re.I,
)
_CODE_HINTS = re.compile(
    r"(```|def |class |SELECT |WITH |#!/|console\.log|fn |impl |package main)",
    re.I,
)
_SIMPLE_HINTS = re.compile(
    r"^\s*("
    r"hi+|hello|hey|thanks|thank you|ok|okay|yes|no|yep|nope|"
    r"what('?s| is) (your|the) (name|model|version)|"
    r"ping|test|who are you"
    r")[\s\.\!\?]*$",
    re.I,
)


def extract_user_text(messages: list[Any], *, limit: int = 4000) -> str:
    parts: list[str] = []
    for m in messages or []:
        role = getattr(m, "role", None)
        content = getattr(m, "content", None)
        if isinstance(m, dict):
            role = m.get("role", role)
            content = m.get("content", content)
        if (role or "").lower() not in {"user", "human"}:
            continue
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                elif isinstance(block, str):
                    parts.append(block)
    text = "\n".join(parts).strip()
    return text[:limit]


def heuristic_route(
    text: str,
    *,
    has_tools: bool = False,
    source_model: str = "chat-auto",
) -> RouteDecision:
    raw = (text or "").strip()
    n = len(raw)
    if has_tools:
        return RouteDecision(
            complexity="complex",
            alias="chat-standard",
            prefer_speculative=True,
            reason="tools requested",
            method="heuristic",
            source_model=source_model,
        )
    if not raw or _SIMPLE_HINTS.match(raw) or n < 48:
        return RouteDecision(
            complexity="simple",
            alias="chat-compact",
            prefer_speculative=False,
            reason="short/greeting heuristic",
            method="heuristic",
            source_model=source_model,
        )
    planish = bool(_PLAN_HINTS.search(raw))
    codeish = bool(_CODE_HINTS.search(raw))
    if planish or (codeish and n > 280) or n > 1200:
        # Prefer extreme when available; resolve soft-falls if missing.
        return RouteDecision(
            complexity="complex",
            alias="chat-extreme",
            prefer_speculative=True,
            reason="plan/code/long heuristic",
            method="heuristic",
            source_model=source_model,
        )
    if codeish or n > 320:
        return RouteDecision(
            complexity="standard",
            alias="chat-standard",
            prefer_speculative=True,
            reason="moderate length/code heuristic",
            method="heuristic",
            source_model=source_model,
        )
    return RouteDecision(
        complexity="simple",
        alias="chat-compact",
        prefer_speculative=False,
        reason="default compact heuristic",
        method="heuristic",
        source_model=source_model,
    )


def _parse_llm_complexity(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Prefer JSON blob if present.
    try:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            obj = json.loads(text[start : end + 1])
            c = str(obj.get("complexity") or "").strip().lower()
            if c in {"simple", "standard", "complex"}:
                return c
    except Exception:  # noqa: BLE001
        pass
    low = text.lower()
    for c in ("simple", "standard", "complex"):
        if re.search(rf"\b{c}\b", low):
            return c
    return None


async def llm_refine_complexity(svc: Any, text: str) -> str | None:
    """Ask chat-compact for a one-token complexity label. Never raises."""
    try:
        from pantry.resolve import find_by_model_string
        from pantry.schemas import ChatMessage

        packages = svc.packages()
        classifier = find_by_model_string(
            "chat-compact", packages, is_ready=getattr(svc, "_ready", None)
        )
        if classifier is None:
            return None
        store = getattr(svc, "store", None)
        if store is not None and not store.weights_ready(classifier):
            return None
        runtime = svc.runtimes.for_manifest(classifier)
        prompt = (
            "Classify the user request complexity. "
            'Reply with JSON only: {"complexity":"simple"|"standard"|"complex"}.\n'
            "simple = greeting, trivia, one short sentence.\n"
            "standard = normal Q&A or short coding help.\n"
            "complex = multi-step plan, large code, deep analysis, agents/tools.\n\n"
            f"USER:\n{text[:1500]}"
        )
        out = await runtime.complete(
            classifier,
            [ChatMessage(role="user", content=prompt)],
            max_tokens=24,
            temperature=0.0,
            prefer_speculative=False,
            prefer_prefix_cache=False,
        )
        return _parse_llm_complexity(out)
    except Exception as e:  # noqa: BLE001
        logger.debug("router llm refine failed: %s", e)
        return None


async def route_chat_request(
    svc: Any,
    *,
    model: str,
    messages: list[Any],
    has_tools: bool = False,
) -> RouteDecision:
    """Return a routing decision for a chat request."""
    text = extract_user_text(messages)
    decision = heuristic_route(text, has_tools=has_tools, source_model=model)
    if router_llm_enabled() and decision.complexity != "simple":
        refined = await llm_refine_complexity(svc, text)
        if refined:
            alias = COMPLEXITY_TO_ALIAS.get(refined, decision.alias)
            # If extreme missing later, resolve will fall through — keep alias.
            if refined == "complex":
                prefer_spec = True
            elif refined == "standard":
                prefer_spec = True
            else:
                prefer_spec = False
            decision = RouteDecision(
                complexity=refined,
                alias=alias,
                prefer_speculative=prefer_spec,
                reason=f"{decision.reason}; llm→{refined}",
                method="heuristic+llm",
                source_model=model,
            )
    # If extreme requested but unavailable, fall back at resolve time.
    return decision


def resolve_routed_package(svc: Any, decision: RouteDecision) -> Any:
    """Map decision alias → package, with soft fallbacks."""
    from pantry.resolve import find_by_model_string

    packages = svc.packages()
    ready = getattr(svc, "_ready", None)
    for alias in (decision.alias, "chat-standard", "chat-compact"):
        pkg = find_by_model_string(alias, packages, is_ready=ready)
        if pkg is not None:
            return pkg
    raise LookupError(f"router could not resolve alias {decision.alias}")
