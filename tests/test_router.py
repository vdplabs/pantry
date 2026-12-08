from __future__ import annotations

from pantry.router import (
    extract_user_text,
    heuristic_route,
    router_enabled,
    should_route_model,
)


def test_should_route_aliases(monkeypatch):
    monkeypatch.delenv("PANTRY_ROUTER", raising=False)
    assert should_route_model("chat-auto")
    assert should_route_model("auto")
    assert not should_route_model("chat-standard")
    assert not should_route_model("local.qwen2.5-32b-instruct-4bit.standard.v1")
    monkeypatch.setenv("PANTRY_ROUTER", "1")
    assert should_route_model("chat-standard")
    assert should_route_model("default")
    assert router_enabled()


def test_heuristic_greeting_is_simple():
    d = heuristic_route("Hello!", source_model="chat-auto")
    assert d.complexity == "simple"
    assert d.alias == "chat-compact"
    assert d.prefer_speculative is False


def test_heuristic_plan_is_complex():
    d = heuristic_route(
        "Please design an architecture and implement a multi-step plan "
        "to refactor our auth service with trade-offs.",
        source_model="chat-auto",
    )
    assert d.complexity == "complex"
    assert d.alias == "chat-extreme"
    assert d.prefer_speculative is True


def test_heuristic_tools_force_complex():
    d = heuristic_route("hi", has_tools=True, source_model="chat-auto")
    assert d.complexity == "complex"
    assert d.alias == "chat-standard"


def test_heuristic_short_prompt_is_compact():
    d = heuristic_route("Write a one-sentence haiku about speed.")
    assert d.alias == "chat-compact"
    assert d.complexity == "simple"


def test_extract_user_text_from_messages():
    class Msg:
        def __init__(self, role, content):
            self.role = role
            self.content = content

    text = extract_user_text(
        [
            Msg("system", "ignore"),
            Msg("user", "first"),
            Msg("assistant", "nope"),
            Msg("user", "second"),
        ]
    )
    assert "first" in text and "second" in text
