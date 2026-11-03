"""Optional Model Context Protocol (MCP) stdio server for Pantry.

Exposes resolve + chat + health tools so agents talk to models only through
Pantry. Requires the optional ``mcp`` extra:

    pip install 'pantry[mcp]'
    pantry mcp
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
import typer


def _base_url() -> str:
    host = os.environ.get("PANTRY_HOST", "127.0.0.1")
    port = os.environ.get("PANTRY_PORT", "18787")
    return os.environ.get("PANTRY_API_URL", f"http://{host}:{port}").rstrip("/")


def _headers() -> dict[str, str]:
    key = os.environ.get("PANTRY_API_KEY", "").strip()
    if key:
        return {"Authorization": f"Bearer {key}"}
    return {}


def _client() -> httpx.Client:
    return httpx.Client(base_url=_base_url(), headers=_headers(), timeout=120.0)


def _load_mcp_server_cls() -> Any:
    """Return FastMCP (mcp 1.x) or MCPServer (mcp 2.x)."""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError as e:
        raise SystemExit(
            "MCP SDK not importable (need package extra 'mcp').\n"
            "From a source checkout:  pip install -e '.[mcp]'\n"
            "From PyPI once published: pip install 'pantry[mcp]'\n"
            f"Import error: {e}"
        ) from e


def run_mcp_stdio() -> None:
    Server = _load_mcp_server_cls()
    mcp = Server("pantry")

    @mcp.tool()
    def pantry_health() -> dict[str, Any]:
        """Return Pantry daemon health (no prompts)."""
        with _client() as c:
            r = c.get("/v1/health")
            r.raise_for_status()
            return r.json()

    @mcp.tool()
    def pantry_resolve(
        modality: str = "chat",
        quality: str | None = None,
        ram_gb_max: float | None = None,
        task: str | None = None,
    ) -> dict[str, Any]:
        """Capability-resolve a package id from intent (metadata only)."""
        body: dict[str, Any] = {"modality": modality}
        if quality:
            body["quality"] = quality
        if ram_gb_max is not None:
            body["ram_gb_max"] = ram_gb_max
        if task:
            body["task"] = task
        with _client() as c:
            r = c.post("/v1/resolve", json=body)
            r.raise_for_status()
            return r.json()

    @mcp.tool()
    def pantry_chat(
        prompt: str,
        model: str = "chat-standard",
        max_tokens: int = 512,
        temperature: float = 0.7,
    ) -> dict[str, Any]:
        """Chat completion through Pantry's OpenAI-compatible API (not a direct model path)."""
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        with _client() as c:
            r = c.post("/v1/chat/completions", json=body)
            r.raise_for_status()
            data = r.json()
        # Return a compact view; agents still receive the completion text.
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        return {
            "model": data.get("model"),
            "package_id": data.get("package_id"),
            "content": message.get("content"),
            "usage": data.get("usage"),
        }

    @mcp.tool()
    def pantry_list_models() -> dict[str, Any]:
        """List models exposed by Pantry."""
        with _client() as c:
            r = c.get("/v1/models")
            r.raise_for_status()
            return r.json()

    mcp.run(transport="stdio")


def register_cli(app: typer.Typer) -> None:
    @app.command("mcp")
    def mcp_cmd(
        host: str = typer.Option("127.0.0.1", "--host", envvar="PANTRY_HOST"),
        port: int = typer.Option(18787, "--port", envvar="PANTRY_PORT"),
    ) -> None:
        """Run an MCP stdio server that proxies tools to a running pantry daemon."""
        os.environ.setdefault("PANTRY_HOST", host)
        os.environ.setdefault("PANTRY_PORT", str(port))
        typer.echo(
            json.dumps({"mcp": "starting", "api": _base_url()}, indent=2),
            err=True,
        )
        run_mcp_stdio()
